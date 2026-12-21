import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from httpx2 import ASGITransport, AsyncClient, ReadError
from sqlalchemy.exc import OperationalError

from app.api.v1 import ingest as ingest_api
from app.api.v1.deps import IngestPrincipal, ingest_principal
from app.api.v1.ingest import get_quota
from app.core.settings import IngestQuotaSettings, SettingsError, load_auth_settings
from app.ingest import storage
from app.ingest.decode import MAX_BODY_BYTES, MAX_TEXT_BYTES
from app.ingest.quota import IngestQuota
from app.ingest.search_text import search_rows

FIXTURES = (
    Path(__file__).resolve().parents[3] / "docs" / "contracts" / "v1" / "fixtures"
)
CASES = json.loads((FIXTURES / "cases.json").read_bytes())
PATH = "/v1/ingest"
ORIGIN = "https://dashboard.test"
HEADERS = {"Content-Type": "application/json"}
PROJECT_A = UUID(int=1)
PROJECT_B = UUID(int=2)
MARKER = "synthetic-private-marker"


def fixture_bytes(name="valid-nested.json"):
    return (FIXTURES / name).read_bytes()


def assert_error(response, status, code, pointer=None):
    assert response.status_code == status
    request_id = response.headers["x-request-id"]
    assert str(UUID(request_id)) == request_id
    expected = {"code": code, "request_id": request_id}
    if pointer is not None:
        expected["pointer"] = pointer
    assert response.json() == expected
    assert response.headers["cache-control"] == "no-store"


class MemoryTransaction:
    """Exercise the real validator, comparison and transaction boundary without SQL."""

    def __init__(self):
        self.rows = {}
        self.traces = set()
        self.attempts = 0
        self.fail_commit = False
        self.search_rows = []

    @asynccontextmanager
    async def session(self):
        yield self

    @asynccontextmanager
    async def begin(self):
        self.attempts += 1
        self.staged = dict(self.rows)
        self.staged_traces = set(self.traces)
        yield
        if self.fail_commit:
            raise OperationalError(MARKER, {"submitted": MARKER}, OSError(MARKER))
        self.rows = self.staged
        self.traces = self.staged_traces

    async def lock_trace(self, db, project, trace, start):
        assert db is self
        self.staged_traces.add((project, trace))

    async def insert_spans(self, db, project, rows):
        assert db is self
        accepted = set()
        fingerprints = {}
        for span_id, row in rows.items():
            key = (project, span_id)
            if key not in self.staged:
                assert row["project_id"] == project
                assert (project, row["trace_id"]) in self.staged_traces
                self.staged[key] = row
                accepted.add(span_id)
            fingerprints[span_id] = self.staged[key]["ingest_fingerprint"]
        return accepted, fingerprints

    async def record_estimates(self, db, project, span_ids):
        assert db is self
        assert set(span_ids) == {
            key[1]
            for key, row in self.staged.items()
            if key not in self.rows and key[0] == project and row["kind"] == "model"
        }
        assert len(set(span_ids)) == len(span_ids)

    async def record_search_text(self, db, project, spans):
        assert db is self
        rows = search_rows(project, spans)
        assert all(row["project_id"] == project for row in rows)
        self.search_rows.extend(rows)

    async def update_traces(self, db, project, rows):
        assert db is self
        assert all((project, row["span_id"]) in self.staged for row in rows)


@pytest.fixture
def endpoint(probe_app, monkeypatch):
    database = MemoryTransaction()
    monkeypatch.setattr(storage, "_lock_trace", database.lock_trace)
    monkeypatch.setattr(storage, "_insert_spans", database.insert_spans)
    monkeypatch.setattr(storage, "record_estimates", database.record_estimates)
    monkeypatch.setattr(storage, "record_search_text", database.record_search_text)
    monkeypatch.setattr(storage, "_update_traces", database.update_traces)
    app = probe_app(session_factory=database.session)

    async def principal(request: Request):
        project = (
            PROJECT_B if request.headers.get("x-test-project") == "b" else PROJECT_A
        )
        return IngestPrincipal(
            project, request.headers.get("x-test-key", "synthetic-key-id")
        )

    app.dependency_overrides[ingest_principal] = principal
    with TestClient(app, base_url=ORIGIN) as client:
        yield app, client, database


def test_published_cases(endpoint):
    _, client, database = endpoint
    for case in CASES["cases"]:
        before = database.rows.copy(), database.traces.copy()
        response = client.post(
            PATH, content=fixture_bytes(case["request"]), headers=HEADERS
        )
        expected = case["expected"]
        assert response.status_code == expected["status"], case["name"]
        body = response.json()
        if response.status_code != 200:
            assert response.headers["x-request-id"] == body["request_id"]
            body["request_id"] = CASES["request_id"]
            assert (database.rows, database.traces) == before
        assert body == expected["body"], case["name"]
        assert len(database.rows) == case["stored"]


def test_missing_key_and_dashboard_cookie_are_rejected_before_reading(
    probe_app, stub_session_factory
):
    def chunks():
        raise AssertionError("body read without an ingest key")
        yield b""

    app = probe_app(session_factory=stub_session_factory)
    with TestClient(app, base_url=ORIGIN) as client:
        assert_error(client.post(PATH, content=chunks()), 401, "unauthenticated")
        client.cookies.set("__Host-noinxtrace_session", "synthetic-session")
        response = client.post(PATH, content=chunks())
        assert_error(response, 401, "unauthenticated")
        assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize(
    "raw", [b'{"a":1,"\\u0061":2}', b"[NaN]", b"[Infinity]", b'"\xff"', b"{} trailing"]
)
def test_malformed_wire_never_opens_span_transaction(endpoint, raw):
    _, client, db = endpoint
    assert_error(client.post(PATH, content=raw, headers=HEADERS), 400, "malformed_json")
    assert db.attempts == 0


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Content-Type": "text/plain"},
        {"Content-Type": "application/json; charset=latin1"},
        {"Content-Type": "application/json; charset=utf-8; charset=utf-8"},
        HEADERS | {"Content-Encoding": "gzip"},
        [("Content-Type", "application/json"), ("Content-Type", "application/json")],
    ],
)
def test_media_rejected_before_body_read(endpoint, headers):
    _, client, db = endpoint

    def chunks():
        raise AssertionError("body read despite unsupported representation")
        yield b""

    assert_error(
        client.post(PATH, content=chunks(), headers=headers),
        415,
        "unsupported_media_type",
    )
    assert db.attempts == 0


def test_accepted_media_and_exact_byte_limit(endpoint):
    _, client, _ = endpoint
    raw = fixture_bytes().ljust(MAX_BODY_BYTES, b" ")
    response = client.post(
        PATH,
        content=raw,
        headers={
            "Content-Type": ' APPLICATION/JSON ;\tChArSeT = "UTF-8"\t',
            "Content-Encoding": " IdEnTiTy\t",
        },
    )
    assert response.status_code == 200
    assert response.json()["accepted"] == 2


def test_declared_and_streamed_oversize_stop_reading(endpoint):
    app, client, db = endpoint

    def unused():
        raise AssertionError("body read despite oversized Content-Length")
        yield b""

    async def oversized():
        yield b" " * MAX_BODY_BYTES
        yield b" "
        raise AssertionError("body read beyond oversized chunk")

    assert_error(
        client.post(
            PATH,
            content=unused(),
            headers=HEADERS
            | {
                "Content-Length": str(MAX_BODY_BYTES + 1),
            },
        ),
        413,
        "payload_too_large",
    )

    async def exercise_stream():
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url=ORIGIN
        ) as async_client:
            response = await async_client.post(
                PATH, content=oversized(), headers=HEADERS
            )
        assert_error(response, 413, "payload_too_large")

    asyncio.run(exercise_stream())
    assert db.attempts == 0


def test_total_body_deadline_returns_503_and_releases_slot(endpoint):
    app, _, db = endpoint
    app.state.context = replace(
        app.state.context,
        settings=load_auth_settings(
            {
                "NOINXTRACE_ALLOWED_ORIGINS": ORIGIN,
                "NOINXTRACE_INGEST_BODY_TIMEOUT_SECONDS": "1",
                "NOINXTRACE_INGEST_MAX_IN_FLIGHT": "1",
            }
        ),
    )

    async def trickle_body():
        while True:
            yield b" "
            await asyncio.sleep(0.05)

    async def exercise():
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url=ORIGIN
        ) as client:
            response = await client.post(PATH, content=trickle_body(), headers=HEADERS)
            assert_error(response, 503, "temporarily_unavailable")
            assert response.headers["retry-after"] == "5"
            assert db.attempts == 0
            retry = await client.post(PATH, content=fixture_bytes(), headers=HEADERS)
            assert retry.status_code == 200

    asyncio.run(asyncio.wait_for(exercise(), timeout=5))


def test_in_flight_limit_rejects_before_body_read_and_holds_through_commit(
    endpoint, monkeypatch
):
    app, _, db = endpoint
    app.state.context = replace(
        app.state.context,
        settings=load_auth_settings(
            {
                "NOINXTRACE_ALLOWED_ORIGINS": ORIGIN,
                "NOINXTRACE_INGEST_MAX_IN_FLIGHT": "1",
            }
        ),
    )

    async def exercise():
        reading = asyncio.Event()
        finish_reading = asyncio.Event()
        committing = asyncio.Event()
        finish_commit = asyncio.Event()
        begin = db.begin

        @asynccontextmanager
        async def paused_commit():
            async with begin():
                yield
                committing.set()
                await finish_commit.wait()

        monkeypatch.setattr(db, "begin", paused_commit)

        async def body():
            reading.set()
            await finish_reading.wait()
            yield fixture_bytes()

        async def unread():
            raise AssertionError("body read while all ingest slots were busy")
            yield b""

        other_project = HEADERS | {"X-Test-Project": "b"}
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url=ORIGIN
        ) as client:
            first = asyncio.create_task(
                client.post(PATH, content=body(), headers=HEADERS)
            )
            try:
                await reading.wait()
                response = await client.post(
                    PATH, content=unread(), headers=other_project
                )
                assert_error(response, 503, "temporarily_unavailable")
                assert response.headers["retry-after"] == "5"
                assert db.attempts == 0

                finish_reading.set()
                await committing.wait()
                response = await client.post(
                    PATH, content=unread(), headers=other_project
                )
                assert_error(response, 503, "temporarily_unavailable")
                assert db.attempts == 1 and not db.rows

                finish_commit.set()
                assert (await first).status_code == 200
                retry = await client.post(
                    PATH, content=fixture_bytes(), headers=other_project
                )
                assert retry.status_code == 200
            finally:
                first.cancel()
                await asyncio.gather(first, return_exceptions=True)

    asyncio.run(asyncio.wait_for(exercise(), timeout=5))


def test_depth_limit_counts_containers_and_ignores_quoted_delimiters(endpoint):
    _, client, db = endpoint
    batch = json.loads(fixture_bytes())
    nested = 'literal [ { " \\ ]' * 30
    for _ in range(12):
        nested = [nested]
    attrs = batch["spans"][0]["attributes"] = {"data": nested}
    assert client.post(PATH, json=batch).status_code == 200
    attrs["data"] = [nested]
    assert_error(client.post(PATH, json=batch), 413, "payload_too_large")
    assert db.attempts == 1


def test_decoded_text_limit_counts_utf8_and_member_names(endpoint):
    _, client, db = endpoint
    batch = json.loads(fixture_bytes())
    batch["spans"][-1]["attributes"] = attrs = {"wide": ["é" * 4096] * 63, "tail": ""}
    attrs["wide"].append("é" * 3500)

    def size(value):
        if isinstance(value, dict):
            return sum(size(key) + size(item) for key, item in value.items())
        if isinstance(value, list):
            return sum(map(size, value))
        return len(value.encode()) if isinstance(value, str) else 0

    attrs["tail"] = "a" * (MAX_TEXT_BYTES - size(batch))
    assert size(batch) == MAX_TEXT_BYTES
    assert client.post(PATH, json=batch).status_code == 200
    attrs["tail"] += "a"
    assert_error(client.post(PATH, json=batch), 413, "payload_too_large")
    assert db.attempts == 1


@pytest.mark.parametrize(
    ("field", "value", "pointer"),
    [
        ("started_at", "2026-02-30T00:00:00.123456Z", "/spans/1/started_at"),
        ("duration_ns", True, None),
        ("duration_ns", 1.0, None),
        (
            "parent_span_id",
            "00000000-0000-4000-8000-000000000002",
            "/spans/1/parent_span_id",
        ),
        (
            "events",
            [{"name": "event", "offset_ns": 86_400_000_000_000}],
            "/spans/1/events/0/offset_ns",
        ),
        (
            "events",
            [{"name": "later", "offset_ns": 1}, {"name": "earlier", "offset_ns": 0}],
            "/spans/1/events/1/offset_ns",
        ),
        ("name", "synthetic\nlabel", None),
        ("model", "synthetic\x7flabel", None),
        ("span_id", "00000000-0000-4000-8000-00000000000A", None),
        ("noise", MARKER, None),
        ("error", {"message": MARKER}, None),
        ("input", {"state": "omitted", "value": MARKER}, None),
        ("output", {"state": "captured"}, None),
        ("attributes", {"nested": [{"--permißion": MARKER}]}, None),
        ("attributes", {"nested": "\x00"}, None),
        ("attributes", {"nested": "\ud800"}, None),
        ("attributes", {"number": 9_007_199_254_740_992}, None),
        ("attributes", {"array": [None] * 65}, None),
        (
            "output",
            {"state": "captured", "value": {str(i): 0 for i in range(33)}},
            None,
        ),
    ],
)
def test_invalid_second_span_never_opens_span_transaction(
    endpoint, field, value, pointer, caplog
):
    _, client, db = endpoint
    batch = json.loads(fixture_bytes())
    batch["spans"][1][field] = value
    response = client.post(PATH, content=json.dumps(batch).encode(), headers=HEADERS)
    assert_error(response, 422, "invalid_batch", pointer)
    assert MARKER not in caplog.text
    assert db.attempts == 0


def test_equivalent_numeric_retry_and_changed_omission(endpoint):
    _, client, db = endpoint
    batch = json.loads(fixture_bytes())
    child = batch["spans"][0]
    batch["spans"].append(dict(child))
    assert client.post(PATH, json=batch).json() == {
        "batch_id": batch["batch_id"],
        "accepted": 2,
        "duplicates": 1,
    }
    batch["spans"].pop()
    batch["batch_id"] = str(UUID(int=20))
    child["attributes"] = {"sample": {"ratios": [-0.0, 0.5, 1.0], "mode": "dry-run"}}
    assert client.post(PATH, json=batch).json()["duplicates"] == 2
    child["attributes"]["sample"]["ratios"][2] = True
    assert_error(client.post(PATH, json=batch), 409, "span_conflict", "/spans/0")
    child["attributes"]["sample"]["ratios"][2] = 1
    batch["spans"][1]["usage"] = {}
    assert_error(client.post(PATH, json=batch), 409, "span_conflict", "/spans/1")
    assert len(db.rows) == 2


def test_changed_in_batch_duplicate_rolls_back_and_same_id_in_other_project_is_allowed(
    endpoint,
):
    _, client, db = endpoint
    batch = json.loads(fixture_bytes())
    child = batch["spans"][0]
    batch["spans"].append(child | {"name": "different synthetic label"})
    assert_error(client.post(PATH, json=batch), 409, "span_conflict", "/spans/2")
    assert not db.rows and not db.traces
    batch["spans"].pop()
    assert client.post(PATH, json=batch).json()["accepted"] == 2
    child["trace_id"] = str(UUID(int=42))
    assert (
        client.post(PATH, json=batch, headers={"X-Test-Project": "b"}).json()[
            "accepted"
        ]
        == 2
    )
    assert_error(client.post(PATH, json=batch), 409, "span_conflict", "/spans/0")
    assert {project for project, _ in db.rows} == {PROJECT_A, PROJECT_B}
    assert (PROJECT_A, UUID(int=42)) not in db.traces


def test_project_and_key_quotas_are_jointly_admitted_scoped_and_refill(endpoint):
    app, client, db = endpoint
    tick = [100.0]
    quota = IngestQuota(
        IngestQuotaSettings(burst=2, per_minute=1, key_burst=1, key_per_minute=1),
        clock=lambda: tick[0],
    )
    app.dependency_overrides[get_quota] = lambda: quota
    assert (
        client.post(PATH, content=fixture_bytes(), headers=HEADERS).status_code == 200
    )

    def unread():
        raise AssertionError("body read after quota rejection")
        yield b""

    rejected = client.post(PATH, content=unread(), headers=HEADERS)
    assert_error(rejected, 429, "rate_limited")
    assert rejected.headers["retry-after"] == "60"
    assert db.attempts == 1
    other_key = HEADERS | {"X-Test-Key": "other-key-id"}
    assert (
        client.post(PATH, content=fixture_bytes(), headers=other_key).status_code == 200
    )
    third_key = HEADERS | {"X-Test-Key": "third-key-id"}
    rejected = client.post(PATH, content=unread(), headers=third_key)
    assert_error(rejected, 429, "rate_limited")
    assert rejected.headers["retry-after"] == "60"
    assert db.attempts == 2
    separate = client.post(
        PATH, content=fixture_bytes(), headers=HEADERS | {"X-Test-Project": "b"}
    )
    assert separate.json()["accepted"] == 2
    tick[0] += 60
    retry = client.post(PATH, content=fixture_bytes(), headers=HEADERS)
    assert retry.json()["duplicates"] == 2


def test_production_buckets_use_server_settings(endpoint, monkeypatch):
    app, client, _ = endpoint
    monkeypatch.setattr(
        ingest_api,
        "IngestQuota",
        lambda settings: IngestQuota(settings, clock=lambda: 0),
    )
    app.state.context = replace(
        app.state.context,
        settings=load_auth_settings(
            {
                "NOINXTRACE_ALLOWED_ORIGINS": ORIGIN,
                "NOINXTRACE_INGEST_BURST": "2",
                "NOINXTRACE_INGEST_REQUESTS_PER_MINUTE": "1",
                "NOINXTRACE_INGEST_KEY_BURST": "1",
                "NOINXTRACE_INGEST_KEY_REQUESTS_PER_MINUTE": "2",
            }
        ),
    )
    assert (
        client.post(PATH, content=fixture_bytes(), headers=HEADERS).status_code == 200
    )
    response = client.post(PATH, content=fixture_bytes(), headers=HEADERS)
    assert_error(response, 429, "rate_limited")
    assert response.headers["retry-after"] == "30"
    assert (
        client.post(
            PATH,
            content=fixture_bytes(),
            headers=HEADERS | {"X-Test-Key": "other-key-id"},
        ).status_code
        == 200
    )
    response = client.post(
        PATH, content=fixture_bytes(), headers=HEADERS | {"X-Test-Key": "third-key-id"}
    )
    assert_error(response, 429, "rate_limited")
    assert response.headers["retry-after"] == "60"


def test_worker_quotas_are_independent(probe_app, auth_settings, stub_session_factory):
    settings = auth_settings(ingest_quota=IngestQuotaSettings(burst=1))

    async def principal():
        return IngestPrincipal(PROJECT_A, "synthetic-key-id")

    for _ in range(2):
        app = probe_app(settings=settings, session_factory=stub_session_factory)
        app.dependency_overrides[ingest_principal] = principal
        with TestClient(app, base_url=ORIGIN) as client:
            assert_error(
                client.post(PATH, content=b"{", headers=HEADERS), 400, "malformed_json"
            )
            assert_error(
                client.post(PATH, content=b"{", headers=HEADERS), 429, "rate_limited"
            )


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("NOINXTRACE_INGEST_BURST", "0"),
        ("NOINXTRACE_INGEST_REQUESTS_PER_MINUTE", "60001"),
        ("NOINXTRACE_INGEST_KEY_BURST", "0"),
        ("NOINXTRACE_INGEST_KEY_REQUESTS_PER_MINUTE", "60001"),
        ("NOINXTRACE_INGEST_BODY_TIMEOUT_SECONDS", "0"),
        ("NOINXTRACE_INGEST_MAX_IN_FLIGHT", "1025"),
    ],
)
def test_invalid_ingest_configuration_refused(name, value):
    with pytest.raises(SettingsError, match=name):
        load_auth_settings({"NOINXTRACE_ALLOWED_ORIGINS": ORIGIN, name: value})


def test_commit_outage_has_safe_503_and_rolls_back(endpoint, caplog):
    app, client, db = endpoint
    app.state.context = replace(
        app.state.context,
        settings=load_auth_settings(
            {
                "NOINXTRACE_ALLOWED_ORIGINS": ORIGIN,
                "NOINXTRACE_INGEST_MAX_IN_FLIGHT": "1",
            }
        ),
    )
    db.fail_commit = True
    first = client.post(PATH, content=fixture_bytes(), headers=HEADERS)
    assert_error(first, 503, "temporarily_unavailable")
    assert first.headers["retry-after"] == "5"
    assert not db.rows and not db.traces
    assert MARKER not in caplog.text
    db.fail_commit = False
    retry = client.post(PATH, content=fixture_bytes(), headers=HEADERS)
    assert retry.status_code == 200
    assert retry.json()["accepted"] == 2


def test_database_connection_failure_during_authentication(probe_app, caplog):
    @asynccontextmanager
    async def unavailable_session():
        raise ConnectionError(MARKER)
        yield

    app = probe_app(session_factory=unavailable_session)

    def quota_must_not_run():
        pytest.fail("quota dependency ran before bearer verification")

    app.dependency_overrides[get_quota] = quota_must_not_run
    with TestClient(app, base_url=ORIGIN) as client:
        response = client.post(PATH, headers={"Authorization": "Bearer synthetic"})
    assert_error(response, 503, "temporarily_unavailable")
    assert response.headers["retry-after"] == "5"
    assert MARKER not in caplog.text


def test_acknowledgement_lost_after_commit_is_retryable(endpoint):
    app, client, db = endpoint

    class DropResponse(ASGITransport):
        async def handle_async_request(self, request):
            response = await super().handle_async_request(request)
            assert response.status_code == 200
            await response.aclose()
            raise ReadError("synthetic response loss", request=request)

    async def send_without_receiving_ack():
        async with AsyncClient(
            transport=DropResponse(app=app), base_url=ORIGIN
        ) as async_client:
            with pytest.raises(ReadError, match="synthetic response loss"):
                await async_client.post(PATH, content=fixture_bytes(), headers=HEADERS)

    asyncio.run(send_without_receiving_ack())
    assert len(db.rows) == 2
    retry = client.post(PATH, content=fixture_bytes(), headers=HEADERS)
    assert retry.status_code == 200
    assert retry.json() == {
        "batch_id": json.loads(fixture_bytes())["batch_id"],
        "accepted": 0,
        "duplicates": 2,
    }


def test_only_new_captured_text_is_offered_to_the_search_projection(endpoint):
    _, client, db = endpoint
    batch = json.loads(fixture_bytes())
    first, second = batch["spans"]
    first["input"] = {"state": "captured", "value": f"prompt {MARKER}"}
    first["output"] = {"state": "masked"}
    second["input"] = {"state": "omitted"}
    second["output"] = {"state": "truncated", "value": ["reply", {"k": "text"}]}
    assert client.post(PATH, json=batch).status_code == 200
    offered = {(row["span_id"], row["field"]): row["body"] for row in db.search_rows}
    assert offered == {
        (UUID(first["span_id"]), "input"): f"prompt {MARKER}",
        (UUID(second["span_id"]), "output"): "reply text",
    }
    # The span rows keep the capture state only.
    stored = {key[1]: row for key, row in db.rows.items()}
    assert stored[UUID(first["span_id"])]["input"] == {"state": "masked"}
    assert stored[UUID(second["span_id"])]["output"] == {"state": "masked"}
    assert MARKER not in repr([row["input"] for row in db.rows.values()])

    # An identical retry adds no rows: nothing new was accepted.
    assert client.post(PATH, json=batch).json()["duplicates"] == 2
    assert len(db.search_rows) == 2
