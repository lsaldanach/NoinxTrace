"""Dataset contract and dashboard authorization tests without PostgreSQL."""

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from asyncpg import ConnectionDoesNotExistError, QueryCanceledError
from fastapi.testclient import TestClient
from sqlalchemy.exc import DBAPIError, OperationalError

from app.api.v1 import read_access
from app.core.authorization import Role
from app.core.sessions import SessionPrincipal, SessionService, csrf_token
from app.dataset_validation import MAX_BODY_BYTES, MAX_CASES, MAX_DEPTH, MAX_VALUE_BYTES
from app.ingest.search_text import extract_text, redact_projected_text
from app.main import create_app

PROJECT = UUID(int=1)
ACTOR = UUID(int=2)
DATASET = UUID(int=3)
REVISION = UUID(int=4)
SESSION = "A" * 43
ORIGIN = "https://dashboard.test"
PATH = f"/v1/datasets/{DATASET}/revisions"
HEADERS = {"Origin": ORIGIN, "X-CSRF-Token": csrf_token(SESSION)}
QUERY = {"project_id": str(PROJECT)}


class StubSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    def begin(self):
        return self

    async def execute(self, statement):
        assert str(statement).startswith(
            ("SET TRANSACTION", "SET LOCAL", "SELECT pg_advisory_xact_lock(")
        )

    async def scalar(self, statement):
        assert str(statement).startswith("SELECT count(*)")
        return 0

    def add(self, dataset):
        assert dataset.project_id == PROJECT

    async def flush(self):
        pass


@pytest.fixture
def dashboard(monkeypatch, auth_settings, peppers):
    settings = auth_settings()
    app = create_app(settings=settings, peppers=peppers, session_factory=StubSession)
    state = {"role": Role.OPERATOR, "enabled": True, "writes": []}

    async def authenticate(self, db, token):
        assert token == SESSION
        return SessionPrincipal(
            ACTOR, "synthetic-user", datetime.now(UTC) + timedelta(hours=1)
        )

    async def role_in_project(self, db, actor, project):
        assert actor == ACTOR
        return state["role"] if project == PROJECT else None

    async def enabled(db, project):
        return project == PROJECT and state["enabled"]

    async def write(db, project, dataset, payload):
        assert (project, dataset) == (PROJECT, DATASET)
        state["writes"].append(payload)
        return REVISION

    monkeypatch.setattr(SessionService, "authenticate", authenticate)
    monkeypatch.setattr(SessionService, "role_in_project", role_in_project)
    monkeypatch.setattr(read_access, "search_enabled", enabled)
    monkeypatch.setattr("app.datasets.create_revision", write)
    with TestClient(app, base_url=ORIGIN) as client:
        client.cookies.set(settings.session_cookie_name, SESSION)
        yield client, state


def synthetic(value=None, **extra):
    return {"provenance": "synthetic", "input": value, "expected_output": None, **extra}


def capture(**extra):
    return {
        "provenance": "capture",
        "source_trace_id": str(ACTOR),
        "source_span_id": str(DATASET),
        **extra,
    }


def post(client, cases, *, version=1, **options):
    return client.post(
        PATH,
        params=QUERY,
        json={"version": version, "cases": cases},
        **({"headers": HEADERS} | options),
    )


@pytest.mark.parametrize(
    "role,status",
    [(None, 404), (Role.VIEWER, 404), (Role.OPERATOR, 201), (Role.ADMIN, 201)],
)
def test_role_matrix(dashboard, role, status):
    client, state = dashboard
    state["role"] = role
    created = client.post(
        "/v1/datasets", params=QUERY, headers=HEADERS, json={"name": "Demo"}
    )
    assert created.status_code == status
    response = post(client, [synthetic()])
    assert response.status_code == status
    assert bool(state["writes"]) == (status == 201)
    if status == 201:
        assert response.json() == {
            "dataset_id": str(DATASET),
            "revision_id": str(REVISION),
            "version": 1,
        }


@pytest.mark.parametrize(
    "failure,retry_after",
    [("flush", "5"), ("commit", None), ("acknowledgement", None)],
)
def test_create_dataset_outage_respects_commit_boundary(
    dashboard, monkeypatch, failure, retry_after
):
    client, _ = dashboard
    committed = []
    timeout = DBAPIError(None, None, QueryCanceledError("synthetic timeout"))

    def add(self, dataset):
        self.pending = dataset

    async def flush(self):
        if failure == "flush":
            raise timeout

    @asynccontextmanager
    async def begin(self):
        yield
        if not hasattr(self, "pending"):
            return
        if failure == "commit":
            raise timeout
        committed.append(self.pending)
        raise OperationalError(
            None,
            None,
            ConnectionDoesNotExistError("synthetic lost commit response"),
            connection_invalidated=True,
        )

    monkeypatch.setattr(StubSession, "add", add)
    monkeypatch.setattr(StubSession, "flush", flush)
    monkeypatch.setattr(StubSession, "begin", begin)
    response = client.post(
        "/v1/datasets", params=QUERY, headers=HEADERS, json={"name": "Demo"}
    )
    assert response.status_code == 503
    assert response.headers.get("retry-after") == retry_after
    assert response.json() == {
        "code": "temporarily_unavailable",
        "request_id": response.headers["x-request-id"],
    }
    assert [dataset.name for dataset in committed] == (
        ["Demo"] if failure == "acknowledgement" else []
    )


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Origin": ORIGIN},
        {"Origin": "https://other.test", "X-CSRF-Token": HEADERS["X-CSRF-Token"]},
        {"Origin": ORIGIN, "X-CSRF-Token": "wrong"},
    ],
)
def test_origin_and_csrf(dashboard, headers):
    client, state = dashboard
    assert post(client, [synthetic()], headers=headers).status_code == 403
    assert not state["writes"]


def test_ingest_key_cannot_substitute_for_dashboard_session(dashboard):
    client, state = dashboard
    client.cookies.clear()
    assert (
        post(
            client,
            [synthetic()],
            headers={**HEADERS, "Authorization": "Bearer synthetic"},
        ).status_code
        == 401
    )
    assert not state["writes"]


def test_capture_requires_content_access(dashboard):
    client, state = dashboard
    state["enabled"] = False
    assert post(client, [synthetic()]).status_code == 201
    assert post(client, [capture()]).status_code == 404
    state["enabled"] = True
    assert post(client, [capture()]).status_code == 201


def test_value_and_case_bounds(dashboard):
    client, state = dashboard
    allowed = "é" * ((MAX_VALUE_BYTES - 2) // 2)
    depth = "fixture"
    for _ in range(MAX_DEPTH):
        depth = [depth]
    for cases in ([synthetic(allowed)], [synthetic(depth)], [synthetic()] * MAX_CASES):
        assert post(client, cases).status_code == 201
    for cases in (
        [synthetic(allowed + "x")],
        [synthetic(expected_output=[depth])],
        [synthetic()] * (MAX_CASES + 1),
        [],
    ):
        assert post(client, cases).status_code == 400
    assert len(state["writes"]) == 3


@pytest.mark.parametrize(
    "cases,version",
    [
        ([{"input": "", "expected_output": ""}], 1),
        ([{"provenance": "synthetic", "input": ""}], 1),
        ([synthetic(source_span_id=str(DATASET))], 1),
        ([capture(input="client override")], 1),
        ([capture(source_span_id="broken")], 1),
        ([synthetic()], True),
        ([synthetic()], 0),
        ([synthetic()], 2**31),
        ([synthetic("\x00")], 1),
        ([synthetic(2**53)], 1),
    ],
)
def test_invalid_payloads(dashboard, cases, version):
    client, state = dashboard
    response = post(client, cases, version=version)
    assert response.status_code == 400
    assert response.json()["code"] == "malformed_json"
    assert not state["writes"]


@pytest.mark.parametrize(
    "raw,status",
    [
        (b'{"version":1,"version":2,"cases":[]}', 400),
        (b'{"input":NaN}', 400),
        (b'{"input":"\\ud800"}', 400),
        (b"\xff", 400),
        (b"[" * 17 + b"]" * 17, 413),
        (b" " * (MAX_BODY_BYTES + 1), 413),
    ],
)
def test_strict_wire_and_request_size(dashboard, raw, status):
    client, state = dashboard
    response = client.post(
        PATH,
        params=QUERY,
        content=raw,
        headers={**HEADERS, "Content-Type": "application/json"},
    )
    assert response.status_code == status
    assert not state["writes"]


def test_rejects_streamed_overflow_and_unsupported_representation(dashboard):
    client, state = dashboard
    response = client.post(
        PATH,
        params=QUERY,
        content=iter([b" " * MAX_BODY_BYTES, b"x"]),
        headers={**HEADERS, "Content-Type": "application/json"},
    )
    assert response.status_code == 413
    response = client.post(
        PATH, params=QUERY, headers={**HEADERS, "Content-Encoding": "gzip"}, json={}
    )
    assert response.status_code == 415
    assert not state["writes"]


def test_immutable_api_methods_and_fields(dashboard):
    client, state = dashboard
    for method in ("PATCH", "PUT", "DELETE", "POST"):
        response = client.request(
            method, f"{PATH}/{REVISION}", params=QUERY, headers=HEADERS
        )
        assert response.status_code == 405
    response = client.post(
        PATH,
        params=QUERY,
        headers=HEADERS,
        content=json.dumps(
            {"version": 1, "cases": [synthetic()], "revision_id": str(REVISION)}
        ),
    )
    # JSON is required before checking the body fields.
    assert response.status_code == 415
    response = client.post(
        PATH,
        params=QUERY,
        headers=HEADERS,
        json={"version": 1, "cases": [synthetic()], "revision_id": str(REVISION)},
    )
    assert response.status_code == 400
    assert not state["writes"]


def test_capture_redaction_only_uses_permitted_text():
    for state in ("omitted", "masked"):
        assert extract_text({"state": state, "value": "hidden fixture"}) is None
    projected = extract_text(
        {
            "state": "captured",
            "value": {
                "text": ["synthetic prompt", "[masked]"],
                "api-key": {"nested": "hidden fixture"},
            },
        }
    )
    assert redact_projected_text(projected) == "synthetic prompt"
    assert redact_projected_text("Bearer " + "SyntheticA0" * 2) is None
    assert redact_projected_text("[masked]") is None


def test_dataset_revision_is_single_head_and_downgrades(monkeypatch):
    monkeypatch.setenv("NOINXTRACE_DATABASE_URL", "postgresql+asyncpg://")
    config = Config(Path(__file__).resolve().parents[1] / "alembic.ini")
    scripts = ScriptDirectory.from_config(config)
    assert scripts.get_heads() == ["0015_drop_span_unique"]
    previous = scripts.get_revision("0015_drop_span_unique").down_revision
    assert previous == "0014_encryption"
    assert scripts.get_revision("0014_encryption").down_revision == "0013_judge"
    assert scripts.get_revision("0013_judge").down_revision == "0012_retention"
    assert scripts.get_revision("0012_retention").down_revision == "0011_ingest_quota"
    assert scripts.get_revision("0011_ingest_quota").down_revision == "0010_eval_runs"
    assert scripts.get_revision("0010_eval_runs").down_revision == "0009_replay"
    assert scripts.get_revision("0009_replay").down_revision == "0008_datasets"
    assert scripts.get_revision("0008_datasets").down_revision == "0007_search_text"
    config.output_buffer = StringIO()
    command.upgrade(config, "0007_search_text:0008_datasets", sql=True)
    upgrade = config.output_buffer.getvalue()
    assert "UNIQUE (dataset_id, version)" in upgrade
    assert upgrade.count("REFERENCES span_search_text") == 2
    assert "DEFERRABLE INITIALLY DEFERRED" in upgrade
    config.output_buffer = StringIO()
    command.downgrade(config, "0008_datasets:0007_search_text", sql=True)
    downgrade = config.output_buffer.getvalue()
    for table in (
        "dataset_capture_content",
        "dataset_cases",
        "dataset_revisions",
        "datasets",
    ):
        assert f"DROP TABLE {table};" in downgrade
    assert "DROP TABLE span_search_text;" not in downgrade
