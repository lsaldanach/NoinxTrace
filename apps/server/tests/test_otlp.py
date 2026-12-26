import asyncio
import builtins
import importlib.util
import json
import os
import time
from base64 import b64encode
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from httpx2 import ASGITransport, AsyncClient

from app.api.v1.deps import IngestPrincipal, ingest_principal
from app.api.v1.ingest import get_quota
from app.core.settings import (
    IngestLimitsSettings,
    SettingsError,
    load_auth_settings,
)
from app.db.admission import AdmissionBusy
from app.db.models import Span, Trace
from app.ingest import storage
from app.ingest.decode import MAX_BODY_BYTES, MAX_TEXT_BYTES
from app.ingest.otlp_mapping import decode_json, decode_protobuf, map_batch
from tests.db import conftest as db_fixtures
from tests.db.test_ingest_db import endpoint as postgres_endpoint
from tests.test_ingest import MemoryTransaction, assert_error

PATH = "/otlp/v1/traces"
ORIGIN = "https://dashboard.test"
HEADERS = {"Content-Type": "application/json"}
PROTOBUF_HEADERS = {"Content-Type": "application/x-protobuf"}
PROJECT = UUID(int=1)
FIXTURES = Path(__file__).parent / "fixtures" / "otlp"
CONTRACT = Path(__file__).resolve().parents[3] / "docs" / "contracts" / "verify.py"

# Reuse the disposable PostgreSQL fixture for the SQL test in this module.
alembic_config = db_fixtures.alembic_config
test_server_url = db_fixtures.test_server_url
fresh_database = db_fixtures.fresh_database
migrated_database = db_fixtures.migrated_database


def fixture_json():
    return json.loads((FIXTURES / "child-first.json").read_bytes())


def spans(payload):
    return payload["resourceSpans"][0]["scopeSpans"][0]["spans"]


def protobuf_module():
    name = "opentelemetry.proto.collector.trace.v1.trace_service_pb2"
    # CI installs the otlp extra: a skip there would pass unnoticed.
    if os.environ.get("CI"):
        return importlib.import_module(name)
    pytest.importorskip("opentelemetry.proto")
    return pytest.importorskip(name)


def protobuf_bytes(payload):
    module = protobuf_module()
    from google.protobuf.json_format import ParseDict

    payload = json.loads(json.dumps(payload))
    for span in spans(payload):
        for key in ("traceId", "spanId", "parentSpanId"):
            if key in span:
                span[key] = b64encode(bytes.fromhex(span[key])).decode("ascii")
    return ParseDict(payload, module.ExportTraceServiceRequest()).SerializeToString()


@pytest.fixture
def endpoint(probe_app, auth_settings, monkeypatch):
    db = MemoryTransaction()
    monkeypatch.setattr(storage, "_lock_trace", db.lock_trace)
    monkeypatch.setattr(storage, "_insert_spans", db.insert_spans)
    monkeypatch.setattr(storage, "record_estimates", db.record_estimates)
    monkeypatch.setattr(storage, "_update_traces", db.update_traces)
    monkeypatch.setattr(storage, "_lock_project", db.lock_project)
    monkeypatch.setattr(storage, "_deleted_spans", db.deleted_spans)

    def build(**settings):
        app = probe_app(
            settings=auth_settings(otlp_enabled=True, **settings),
            session_factory=db.session,
        )

        async def principal():
            return IngestPrincipal(PROJECT, "synthetic-key-id")

        app.dependency_overrides[ingest_principal] = principal
        return app, db

    return build


def test_opt_in_and_authentication_before_body(
    probe_app, auth_settings, stub_session_factory
):
    def unreadable_body():
        raise AssertionError("body must not be read")
        yield b""

    default = probe_app(session_factory=stub_session_factory)
    with TestClient(default, base_url=ORIGIN) as client:
        assert client.post(PATH, content=unreadable_body()).status_code == 404
    enabled = probe_app(
        settings=auth_settings(otlp_enabled=True), session_factory=stub_session_factory
    )
    with TestClient(enabled, base_url=ORIGIN) as client:
        client.cookies.set("__Host-noinxtrace_session", "synthetic-session")
        response = client.post(PATH, content=unreadable_body(), headers=HEADERS)
        assert_error(response, 401, "unauthenticated")
        assert response.headers["www-authenticate"] == "Bearer"

    env = {"NOINXTRACE_ALLOWED_ORIGINS": ORIGIN}
    assert not load_auth_settings(env).otlp_enabled
    assert load_auth_settings(dict(env, NOINXTRACE_OTLP_ENABLED="true")).otlp_enabled
    with pytest.raises(SettingsError, match="NOINXTRACE_OTLP_ENABLED"):
        load_auth_settings(dict(env, NOINXTRACE_OTLP_ENABLED="yes"))


@pytest.mark.parametrize("protobuf", [False, True], ids=["json", "protobuf"])
def test_fixture_passes_contract_and_matches_expected_mapping(protobuf):
    if protobuf:
        protobuf_module()
        data = decode_protobuf((FIXTURES / "child-first.pb").read_bytes())
    else:
        data = decode_json((FIXTURES / "child-first.json").read_bytes())
    mapped = map_batch(data, protobuf=protobuf)
    spec = importlib.util.spec_from_file_location("otlp_contract_verifier", CONTRACT)
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)
    assert verifier.validate_batch(json.dumps(mapped).encode()) == mapped

    child, parent = mapped["spans"]
    assert child == {
        "trace_id": parent["trace_id"],
        "span_id": child["span_id"],
        "parent_span_id": parent["span_id"],
        "name": "chat synthetic-model",
        "kind": "model",
        "status": "success",
        "started_at": "2025-10-09T08:53:20.000001Z",
        "duration_ns": 1700,
        "capture_policy_version": 1,
        "provider": "synthetic-provider",
        "model": "synthetic-response-model",
        "usage": {"input_tokens": 31, "output_tokens": 12},
        "input": {"state": "masked"},
        "output": {"state": "masked"},
    }
    assert parent["parent_span_id"] is None
    assert parent["kind"] == "agent" and parent["status"] == "error"
    assert str(UUID(child["span_id"])) == child["span_id"]
    assert not any("-marker" in json.dumps(span) for span in (child, parent))


def test_child_first_retry_sdk_parity_and_conflict(endpoint, caplog):
    app, db = endpoint()
    data = fixture_json()
    both = spans(data)
    child, parent = both[:]
    parent.pop("status")  # An unset status maps to success.
    child["startTimeUnixNano"] = int(child["startTimeUnixNano"])
    child["traceId"] = child["traceId"].upper()
    both.pop()
    with TestClient(app, base_url=ORIGIN) as client, caplog.at_level("DEBUG"):
        response = client.post(PATH, json=data)
        assert response.status_code == 200 and response.json() == {}
        child_row = next(iter(db.rows.values()))
        assert (PROJECT, child_row["parent_span_id"]) not in db.rows
        both[:] = [parent]
        assert client.post(PATH, json=data).status_code == 200
        assert db.rows[PROJECT, child_row["parent_span_id"]]["status"] == "success"
        before = db.rows.copy()
        both[:] = [child, parent]
        child["attributes"][-1]["value"]["stringValue"] = "changed-unlisted-marker"
        assert client.post(PATH, json=data).status_code == 200
        assert db.rows == before
        sdk = client.post("/v1/ingest", json=map_batch(data))
        assert sdk.status_code == 200
        assert (sdk.json()["accepted"], sdk.json()["duplicates"]) == (0, 2)
        child["name"] = "synthetic-conflict-marker"
        fresh = dict(parent, spanId="2122232425262728")
        both[:] = [fresh, child]
        assert_error(client.post(PATH, json=data), 409, "span_conflict", "/spans/1")
        assert db.rows == before
    assert "-marker" not in caplog.text


def test_protobuf_and_json_retry_share_fingerprints(endpoint):
    module = protobuf_module()
    app, db = endpoint()
    with TestClient(app, base_url=ORIGIN) as client:
        response = client.post(
            PATH,
            content=(FIXTURES / "child-first.pb").read_bytes(),
            headers=PROTOBUF_HEADERS,
        )
        assert response.status_code == 200
        assert response.headers["content-type"] == PROTOBUF_HEADERS["Content-Type"]
        assert (
            response.content == module.ExportTraceServiceResponse().SerializeToString()
        )
        before = db.rows.copy()
        assert len(before) == 2
        assert client.post(PATH, json=fixture_json()).status_code == 200
        assert db.rows == before


def test_json_independent_of_optional_extra(endpoint, monkeypatch):
    real_import = builtins.__import__
    attempted = []

    def without_proto(name, *args, **kwargs):
        if name.startswith(("opentelemetry.proto", "google.protobuf")):
            attempted.append(name)
            raise ModuleNotFoundError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_proto)
    app, db = endpoint()
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.post(PATH, json=fixture_json()).status_code == 200
        assert not attempted
        assert_error(
            client.post(PATH, content=b"", headers=PROTOBUF_HEADERS),
            415,
            "unsupported_media_type",
        )
        assert attempted and len(db.rows) == 2


@pytest.mark.parametrize(
    ("body", "headers", "status", "code"),
    [
        (b"x" * (MAX_BODY_BYTES + 1), HEADERS, 413, "payload_too_large"),
        (b"[" * 17 + b"0" + b"]" * 17, HEADERS, 413, "payload_too_large"),
        (b'"' + b"x" * MAX_TEXT_BYTES + b'x"', HEADERS, 413, "payload_too_large"),
        (b'{"a":1,"\\u0061":2}', HEADERS, 400, "malformed_json"),
        (b'"\xff"', HEADERS, 400, "malformed_json"),
        (b"[NaN]", HEADERS, 400, "malformed_json"),
        (b"{}", {"Content-Type": "text/plain"}, 415, "unsupported_media_type"),
        (b"{}", {**HEADERS, "Content-Encoding": "gzip"}, 415, "unsupported_media_type"),
        (b"{}", HEADERS, 422, "invalid_batch"),
    ],
)
def test_bad_transport_does_not_start_a_transaction(
    endpoint, body, headers, status, code
):
    app, db = endpoint()
    with TestClient(app, base_url=ORIGIN) as client:
        assert_error(client.post(PATH, content=body, headers=headers), status, code)
    assert db.attempts == 0


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("traceId", "00" * 16),
        ("traceId", "00112233445566778899aabbccddeefg"),
        ("spanId", "01"),
        ("parentSpanId", "00" * 8),
        ("startTimeUnixNano", "1"),
        ("endTimeUnixNano", "1759999999999999999"),
        ("endTimeUnixNano", "1760086400000000001"),
        ("endTimeUnixNano", "18446744073709551616"),
        ("status", {"code": 3}),
    ],
)
def test_invalid_span_rejects_the_whole_request(endpoint, field, value):
    app, db = endpoint()
    data = fixture_json()
    spans(data)[1][field] = value
    with TestClient(app, base_url=ORIGIN) as client:
        assert_error(client.post(PATH, json=data), 422, "invalid_batch")
    assert db.attempts == 0


@pytest.mark.parametrize(
    "key",
    [
        "PROJECT_id",
        "Te_nant",
        "principal.name",
        "Actor-Id",
        "Is-Admin",
        "user.id",
        "gen_ai.permission",
        "PRICE",
        "gen_ai.usage.cost",
        "budgetLimit",
        "job_state",
    ],
)
def test_reserved_resource_keys_are_rejected_without_logging(endpoint, key, caplog):
    app, db = endpoint()
    data = fixture_json()
    data["resourceSpans"][0]["resource"]["attributes"][0]["key"] = key
    with TestClient(app, base_url=ORIGIN) as client, caplog.at_level("DEBUG"):
        assert_error(client.post(PATH, json=data), 422, "invalid_batch")
    assert db.attempts == 0
    assert "synthetic-resource-marker" not in caplog.text


def test_capture_denylist_and_token_bounds(endpoint):
    app, db = endpoint()
    data = fixture_json()
    child = spans(data)[0]
    attrs = {item["key"]: item["value"] for item in child["attributes"]}
    with TestClient(app, base_url=ORIGIN) as client:
        content = attrs["gen_ai.input.messages"]
        original = content["stringValue"]
        content["stringValue"] = '[{"content":{"permission_id":"synthetic-marker"}}]'
        assert_error(client.post(PATH, json=data), 422, "invalid_batch")
        content["stringValue"] = original
        usage = attrs["gen_ai.usage.output_tokens"]
        for value in ("2147483648", "-1", True, 2.0):
            usage["intValue"] = value
            assert_error(client.post(PATH, json=data), 422, "invalid_batch")
        usage["intValue"] = "12"
        attrs["gen_ai.request.model"]["stringValue"] = "x" * 129
        assert_error(client.post(PATH, json=data), 422, "invalid_batch")
    assert db.attempts == 0


def test_protobuf_bounds_and_reserved_values(endpoint, caplog):
    protobuf_module()
    app, db = endpoint()
    data = fixture_json()
    value = spans(data)[1]["attributes"][0]["value"]
    with TestClient(app, base_url=ORIGIN) as client, caplog.at_level("DEBUG"):

        def check(raw, status, code):
            assert_error(
                client.post(PATH, content=raw, headers=PROTOBUF_HEADERS), status, code
            )

        check(b"\x0a\x05\x0a", 400, "malformed_json")
        check(b"x" * (MAX_BODY_BYTES + 1), 413, "payload_too_large")
        value["stringValue"] = "x" * (MAX_TEXT_BYTES + 1)
        check(protobuf_bytes(data), 413, "payload_too_large")
        del value["stringValue"]
        nested = {"stringValue": "synthetic-protobuf-marker"}
        for _ in range(10):
            nested = {"arrayValue": {"values": [nested]}}
        value.update(nested)
        check(protobuf_bytes(data), 413, "payload_too_large")
        value.clear()
        value["kvlistValue"] = {
            "values": [
                {
                    "key": "job_state",
                    "value": {"stringValue": "synthetic-protobuf-marker"},
                }
            ]
        }
        check(protobuf_bytes(data), 422, "invalid_batch")
    assert db.attempts == 0
    assert "synthetic-protobuf-marker" not in caplog.text


def test_otlp_shares_sdk_quota_and_in_flight_slots(endpoint, monkeypatch):
    app, db = endpoint()
    quota = app.dependency_overrides[get_quota]()
    quota.take.side_effect = [None, 60]
    data = fixture_json()
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.post("/v1/ingest", json=map_batch(data)).status_code == 200
        assert_error(client.post(PATH, json=data), 429, "rate_limited")

        @asynccontextmanager
        async def busy(sessions, *slots):
            assert slots[-1][0] == "ingest"
            raise AdmissionBusy
            yield

        monkeypatch.setattr("app.api.v1.ingest.held_slot", busy)
        response = client.post(PATH, json=data)
        assert_error(response, 503, "temporarily_unavailable")
        assert response.headers["retry-after"] == "5"
    assert db.attempts == 1


def test_streamed_size_and_total_deadline_release_the_shared_slot(endpoint):
    app, db = endpoint(
        ingest_limits=IngestLimitsSettings(body_timeout_seconds=1, max_in_flight=1)
    )

    async def oversized_body():
        yield b" " * MAX_BODY_BYTES
        yield b" "
        raise AssertionError("body read beyond size bound")

    async def slow_body():
        while True:
            yield b" "
            await asyncio.sleep(0.05)

    async def exercise():
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url=ORIGIN
        ) as client:
            response = await client.post(
                PATH, content=oversized_body(), headers=HEADERS
            )
            assert_error(response, 413, "payload_too_large")
            response = await client.post(PATH, content=slow_body(), headers=HEADERS)
            assert_error(response, 503, "temporarily_unavailable")
            assert response.headers["retry-after"] == "5"
            assert db.attempts == 0
            assert (await client.post(PATH, json=fixture_json())).status_code == 200

    async def bounded_exercise():
        await asyncio.wait_for(exercise(), timeout=5)

    asyncio.run(bounded_exercise())


def test_otlp_commit_failure_is_retryable_and_sanitized(endpoint, caplog):
    app, db = endpoint()
    db.fail_commit = True
    with TestClient(app, base_url=ORIGIN) as client, caplog.at_level("DEBUG"):
        response = client.post(PATH, json=fixture_json())
        assert_error(response, 503, "temporarily_unavailable")
        assert response.headers["retry-after"] == "5"
        assert db.rows == {}
        assert "synthetic-private-marker" not in caplog.text
        db.fail_commit = False
        assert client.post(PATH, json=fixture_json()).status_code == 200
        assert len(db.rows) == 2


def test_postgres_otlp_links_retry_project_scope_and_atomic_rejection(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        project_a, project_b = uuid4(), uuid4()
        async with (
            postgres_endpoint(
                migrated_database,
                auth_settings(otlp_enabled=True),
                peppers,
                [project_a, project_b],
            ) as (app, sessions, (headers_a, headers_b)),
            AsyncClient(transport=ASGITransport(app=app), base_url=ORIGIN) as client,
        ):
            data = fixture_json()
            assert (
                await client.post(PATH, json=data, headers=headers_a)
            ).status_code == 200
            assert (
                await client.post(PATH, json=data, headers=headers_a)
            ).status_code == 200
            assert (
                await client.post(PATH, json=data, headers=headers_b)
            ).status_code == 200
            child, parent = spans(data)
            parent["spanId"] = "2122232425262728"
            child["name"] = "changed synthetic name"
            response = await client.post(PATH, json=data, headers=headers_a)
            assert_error(response, 409, "span_conflict", "/spans/0")
            child["attributes"].append({"key": "price", "value": {"intValue": "0"}})
            assert_error(
                await client.post(PATH, json=data, headers=headers_b),
                422,
                "invalid_batch",
            )
            async with sessions() as db:
                rows = (await db.scalars(sa.select(Span))).all()
                traces = (await db.scalars(sa.select(Trace))).all()
            assert len(rows) == 4
            for project in (project_a, project_b):
                child_row = next(
                    row
                    for row in rows
                    if row.project_id == project and row.parent_span_id
                )
                assert child_row.input == {"state": "masked"}
                assert child_row.output == {"state": "masked"}
                assert any(
                    row.project_id == project
                    and row.trace_id == child_row.trace_id
                    and row.span_id == child_row.parent_span_id
                    for row in rows
                )
            assert {
                (
                    row.project_id,
                    row.span_count,
                    row.error_count,
                    row.input_tokens,
                    row.output_tokens,
                )
                for row in traces
            } == {(project_a, 2, 1, 31, 12), (project_b, 2, 1, 31, 12)}

    asyncio.run(exercise())


def test_a_future_start_is_rejected_with_its_pointer(endpoint):
    app, db = endpoint()
    data = fixture_json()
    later = time.time_ns() + 25 * 3600 * 10**9
    spans(data)[1]["startTimeUnixNano"] = str(later)
    spans(data)[1]["endTimeUnixNano"] = str(later + 1000)
    with TestClient(app, base_url=ORIGIN) as client:
        assert_error(
            client.post(PATH, json=data), 422, "invalid_batch", "/spans/1/started_at"
        )
    assert db.attempts == 0
