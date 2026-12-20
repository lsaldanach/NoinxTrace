"""Trace read boundary tests with synthetic data and local doubles."""

from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import DBAPIError

from app.core.authorization import Role
from app.core.sessions import SessionPrincipal, SessionService
from app.main import create_app
from app.read import metrics, repository
from app.read.cursors import UTC, Position
from app.read.presentation import span_summary

PROJECT = UUID(int=1)
OTHER_PROJECT = UUID(int=2)
ACTOR = UUID(int=3)
NOW = datetime(2026, 12, 18, tzinfo=UTC)
PATH = "/v1/traces"


class ReadSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    def begin(self):
        return self

    async def execute(self, statement):
        assert str(statement).startswith(("SET TRANSACTION", "SET LOCAL"))


@pytest.fixture
def trace_client(auth_settings, peppers, monkeypatch):
    settings = auth_settings()
    app = create_app(settings=settings, peppers=peppers, session_factory=ReadSession)
    memberships = {PROJECT: Role.VIEWER, OTHER_PROJECT: Role.VIEWER}

    async def authenticate(self, db, token):
        return SessionPrincipal(ACTOR, "synthetic-reader", NOW + timedelta(hours=1))

    async def role_in_project(self, db, actor, project_id):
        assert actor == ACTOR
        return memberships.get(project_id)

    monkeypatch.setattr(SessionService, "authenticate", authenticate)
    monkeypatch.setattr(SessionService, "role_in_project", role_in_project)
    with TestClient(app, base_url="https://dashboard.test") as client:
        client.cookies.set(settings.session_cookie_name, "A" * 43)
        yield client, memberships


def assert_error(response, status, code):
    assert response.status_code == status
    assert response.json() == {
        "code": code,
        "request_id": response.headers["x-request-id"],
    }
    assert response.headers["cache-control"] == "no-store"


def test_metrics_validate_scope_window_and_recheck_access(trace_client, monkeypatch):
    client, memberships = trace_client
    params = {"project_id": str(PROJECT)}
    trace = UUID(int=18)
    reads = []

    async def query(db, project_id, trace_id, window):
        reads.append((project_id, trace_id, window))
        return {"trace_count": 0}

    monkeypatch.setattr(metrics, "trace_metrics", query)
    path = "/v1/metrics"
    response = client.get(path, params=params)
    assert response.json() == {"trace_count": 0}
    assert response.headers["cache-control"] == "no-store"
    start, end = reads[0][2]
    assert end - start == timedelta(days=31)
    assert_error(
        client.get(path, params={**params, "trace_id": str(trace)}), 404, "forbidden"
    )
    for extra in [
        {"trace_id": "invalid"},
        {"trace_id": str(trace), "started_from": "2026-01-01T00:00:00Z"},
        {
            "started_from": "2026-01-01T00:00:00Z",
            "started_before": "2026-03-01T00:00:00Z",
        },
        {"price": "0"},
    ]:
        assert_error(client.get(path, params=params | extra), 400, "malformed_json")
    assert_error(
        client.get(path, params=[("project_id", str(PROJECT))] * 2),
        400,
        "malformed_json",
    )
    del memberships[PROJECT]
    assert_error(client.get(path, params=params), 404, "forbidden")
    client.cookies.clear()
    assert_error(
        client.get(path, params=params, headers={"Authorization": "Bearer synthetic"}),
        401,
        "unauthenticated",
    )
    assert reads == [(PROJECT, None, (start, end)), (PROJECT, trace, None)]


def test_metrics_overflow_never_returns_partial_totals(trace_client, monkeypatch):
    client, _ = trace_client
    execute = ReadSession.execute

    async def oversized(self, statement):
        if not getattr(statement, "is_select", False):
            return await execute(self, statement)
        return SimpleNamespace(
            one=lambda: SimpleNamespace(trace_count=1, elapsed=1, summed=1),
            all=lambda: [None] * (metrics.MAX_BUCKETS + 1),
        )

    monkeypatch.setattr(ReadSession, "execute", oversized)
    response = client.get("/v1/metrics", params={"project_id": str(PROJECT)})
    assert_error(response, 413, "payload_too_large")


def test_trace_cursor_keeps_window_and_rechecks_access(trace_client, monkeypatch):
    client, memberships = trace_client
    windows = []
    position = Position(NOW, UUID(int=4))

    async def query(db, project_id, window, filters, after, limit):
        assert project_id == PROJECT and limit == 1
        assert filters.model == "synthetic"
        windows.append(window)
        return ([], position) if after is None else ([], None)

    monkeypatch.setattr(repository, "list_traces", query)
    params = {"project_id": str(PROJECT), "limit": "1", "model": "synthetic"}
    first = client.get(PATH, params=params)
    assert first.status_code == 200
    cursor = first.json()["next_cursor"]
    response = client.get(PATH, params={**params, "cursor": cursor})
    assert response.status_code == 200 and response.json()["next_cursor"] is None
    assert len(windows) == 2 and windows[0] == windows[1]

    changed = ("A" if cursor[0] != "A" else "B") + cursor[1:]
    for overrides in (
        {"cursor": changed},
        {"cursor": cursor + "="},
        {"cursor": cursor, "model": "changed"},
        {"cursor": cursor, "project_id": str(OTHER_PROJECT)},
    ):
        assert_error(
            client.get(PATH, params={**params, **overrides}), 400, "malformed_json"
        )
    assert_error(
        client.get(
            f"{PATH}/{position.id}",
            params={"project_id": str(PROJECT), "cursor": cursor},
        ),
        400,
        "malformed_json",
    )
    del memberships[PROJECT]
    assert_error(
        client.get(PATH, params={**params, "cursor": cursor}), 404, "forbidden"
    )
    assert len(windows) == 2


@pytest.mark.parametrize(
    "params",
    [
        [("limit", "0")],
        [("limit", "101")],
        [("limit", "1"), ("limit", "2")],
        [("limit", "9" * 8200)],
        [("search", "synthetic")],
        [("started_from", "2026-02-30T00:00:00Z")],
        [
            ("started_from", "2026-12-01T00:00:00Z"),
            ("started_before", "2026-11-01T00:00:00Z"),
        ],
        [
            ("started_from", "2026-01-01T00:00:00Z"),
            ("started_before", "2026-03-01T00:00:00Z"),
        ],
        [("status", "pending")],
        [("model", "m" * 129)],
        [("attributes", '{"secret":"marker"}')],
        [("attributes", '{"environment":"test","environment":"prod"}')],
        [("attributes", '{"environment":{"x":"nested"}}')],
        [("attributes", '{"environment":"\\ud800"}')],
    ],
)
def test_trace_queries_reject_out_of_bounds_inputs(trace_client, params):
    client, _ = trace_client
    assert_error(
        client.get(PATH, params=[("project_id", str(PROJECT)), *params]),
        400,
        "malformed_json",
    )


def test_trace_read_requires_cookie_and_conceals_foreign_resources(
    trace_client, monkeypatch
):
    client, memberships = trace_client
    del memberships[OTHER_PROJECT]

    async def read_detail(db, project, trace_id, after, limit):
        assert project == PROJECT

    monkeypatch.setattr(repository, "trace_detail", read_detail)
    url = f"{PATH}/{UUID(int=9)}"
    for path, project in ((PATH, OTHER_PROJECT), (url, OTHER_PROJECT), (url, PROJECT)):
        assert_error(
            client.get(path, params={"project_id": str(project)}), 404, "forbidden"
        )
    client.cookies.clear()
    assert_error(
        client.get(
            url,
            params={"project_id": str(PROJECT)},
            headers={"Authorization": "Bearer synthetic"},
        ),
        401,
        "unauthenticated",
    )


@pytest.mark.parametrize(
    ("path", "module", "name"),
    [(PATH, repository, "list_traces"), ("/v1/metrics", metrics, "trace_metrics")],
)
def test_trace_read_timeout_uses_safe_error_contract(
    trace_client, monkeypatch, path, module, name
):
    client, _ = trace_client

    class Canceled(Exception):
        sqlstate = "57014"

    async def query(*args):
        raise DBAPIError(None, None, Canceled("synthetic database detail"))

    monkeypatch.setattr(module, name, query)
    response = client.get(path, params={"project_id": str(PROJECT)})
    assert_error(response, 503, "temporarily_unavailable")
    assert response.headers["retry-after"] == "5"


def test_span_projection_exposes_capture_state_and_safe_metadata_only():
    marker = "synthetic-private-marker"
    row = SimpleNamespace(
        span_id=UUID(int=8),
        parent_span_id=UUID(int=7),
        parent_missing=True,
        name="synthetic",
        kind="model",
        status="error",
        started_at=NOW,
        duration_ns=4,
        provider="synthetic",
        model="synthetic-model",
        input_tokens=None,
        output_tokens=0,
        attributes={"private": marker},
        events=[{"name": "queued", "offset_ns": 1, "attributes": {"private": marker}}],
        input_state="masked",
        output_state="omitted",
        input={"value": marker},
        error_class="unsafe text",
        error_code="SYNTHETIC",
        capture_policy_version=1,
        ingest_fingerprint=marker,
    )
    result = span_summary(row)
    assert result["input"] == {"state": "masked"}
    assert result["output"] == {"state": "omitted"}
    assert result["error"] == {"code": "SYNTHETIC"}
    assert result["events"] == [{"name": "queued", "offset_ns": 1}]
    assert result["input_tokens"] is None and result["output_tokens"] == 0
    assert result["parent_missing"] is True
    assert marker not in str(result)


def test_trace_graph_checks_missing_links_and_disconnected_cycles():
    root, child, first, second = (UUID(int=index) for index in range(1, 5))
    assert repository.graph_is_partial([])
    assert repository.graph_is_partial([(child, root)])
    assert repository.graph_is_partial([(root, None), (first, second), (second, first)])
    assert not repository.graph_is_partial([(child, root), (root, None)])
