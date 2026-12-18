"""Boundary checks that must pass without touching the database."""

import json
import logging
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.ingest_keys import format_key, generate_key_parts
from app.core.sessions import csrf_token, new_token

ORIGIN = "https://dashboard.test"
OTHER_ORIGIN = "https://attacker.test"
ERROR_SCHEMA = (
    Path(__file__).resolve().parents[3]
    / "docs"
    / "contracts"
    / "v1"
    / "error.schema.json"
)


def assert_uniform_unauthenticated(response):
    assert response.status_code == 401
    body = response.json()
    assert set(body) == {"code", "request_id"}
    assert body["code"] == "unauthenticated"
    assert response.headers["cache-control"] == "no-store"
    return body


@pytest.fixture
def client(probe_app, stub_session_factory):
    app = probe_app(session_factory=stub_session_factory)
    with TestClient(
        app, base_url="https://dashboard.test", raise_server_exceptions=False
    ) as client:
        yield client


def test_anonymous_dashboard_requests_get_one_401_without_a_database_read(client):
    for method, path in (
        ("GET", "/v1/session"),
        ("DELETE", "/v1/session"),
        ("GET", f"/v1/projects/{uuid4()}"),
        ("GET", f"/v1/projects/{uuid4()}/ingest-keys"),
        ("POST", f"/v1/projects/{uuid4()}/ingest-keys"),
        ("GET", "/v1/projects/not-a-uuid"),
    ):
        body = assert_uniform_unauthenticated(client.request(method, path))
        UUID(body["request_id"])


@pytest.mark.parametrize(
    "cookie",
    ["", "short", "a" * 43 + "!", "a" * 44, "'; DROP TABLE sessions;--"],
)
def test_malformed_session_cookie_is_the_same_401(client, cookie):
    client.cookies.set("__Host-noinxtrace_session", cookie)
    assert_uniform_unauthenticated(client.get("/v1/session"))


def test_ingest_requests_without_a_usable_key_get_the_same_401(client):
    wrong = format_key(*vars_of(generate_key_parts()))
    shapes = [
        {},
        {"Authorization": ""},
        {"Authorization": "Bearer"},
        {"Authorization": "Bearer "},
        {"Authorization": "Basic " + wrong},
        {"Authorization": wrong},
        {"Authorization": "Bearer " + wrong + " extra"},
        {"Authorization": "Bearer " + new_token()},
        {"Authorization": "Bearer nxt_" + "0" * 32 + "_" + "0" * 63},
    ]
    bodies = []
    for headers in shapes:
        response = client.post("/v1/_probe/ingest", headers=headers)
        body = assert_uniform_unauthenticated(response)
        assert response.headers["www-authenticate"] == "Bearer"
        bodies.append({k: v for k, v in body.items() if k != "request_id"})
    assert all(item == bodies[0] for item in bodies)


def vars_of(parts):
    return parts.public_id, parts.secret


def test_a_session_cookie_cannot_authenticate_an_ingest_request(client):
    client.cookies.set("__Host-noinxtrace_session", new_token())
    assert_uniform_unauthenticated(client.post("/v1/_probe/ingest"))


def test_an_ingest_key_cannot_authenticate_a_dashboard_request(client):
    key = format_key(*vars_of(generate_key_parts()))
    headers = {"Authorization": f"Bearer {key}"}
    for path in ("/v1/session", f"/v1/projects/{uuid4()}"):
        assert_uniform_unauthenticated(client.get(path, headers=headers))
    client.cookies.set("__Host-noinxtrace_session", key)
    assert_uniform_unauthenticated(client.get("/v1/session", headers=headers))


def test_login_requires_an_allowed_origin_before_any_other_work(client):
    body = {"username": "someone", "password": "synthetic-passphrase-0001"}
    for headers in (
        {},
        {"Origin": OTHER_ORIGIN},
        {"Origin": "null"},
        {"Origin": ORIGIN + "/"},
        {"Origin": "https://dashboard.test.attacker.test"},
        {"Origin": "http://dashboard.test"},
        {"Origin": "*"},
    ):
        response = client.post("/v1/session", json=body, headers=headers)
        assert response.status_code == 403
        assert response.json()["code"] == "forbidden"
        assert "set-cookie" not in response.headers


def test_login_body_checks_run_before_the_database(client):
    headers = {"Origin": ORIGIN}
    wrong_type = client.post(
        "/v1/session", content=b"{}", headers=headers | {"Content-Type": "text/plain"}
    )
    assert wrong_type.status_code == 415
    assert wrong_type.json()["code"] == "unsupported_media_type"
    assert client.post("/v1/session", headers=headers).status_code == 415
    too_big = client.post(
        "/v1/session",
        content=json.dumps({"username": "a", "password": "b" * 20000}),
        headers=headers | {"Content-Type": "application/json"},
    )
    assert too_big.status_code == 413
    assert too_big.json()["code"] == "payload_too_large"
    for content in (b"{", b"[]", b'{"username": 1}', b'{"username": "a"}', b"null"):
        response = client.post(
            "/v1/session",
            content=content,
            headers=headers | {"Content-Type": "application/json"},
        )
        assert response.status_code == 400
        assert response.json()["code"] == "malformed_json"


def test_validation_errors_do_not_echo_secrets(client):
    marker = "synthetic-marker-passphrase-xyz"
    response = client.post(
        "/v1/session",
        json={"username": "someone", "password": marker, "extra": marker},
        headers={"Origin": ORIGIN},
    )
    assert response.status_code == 400
    assert marker not in response.text
    assert "extra" not in response.text


def test_responses_are_private_and_carry_a_server_request_id(client):
    first = client.get("/v1/session", headers={"X-Request-ID": "client-chosen"})
    second = client.get("/v1/session")
    for response in (first, second):
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-request-id"] == response.json()["request_id"]
    assert first.headers["x-request-id"] != "client-chosen"
    assert first.headers["x-request-id"] != second.headers["x-request-id"]
    not_found = client.get("/v1/does-not-exist")
    assert not_found.status_code == 404
    assert not_found.headers["cache-control"] == "no-store"


def test_interactive_docs_and_schema_are_off(client):
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404


def test_no_cross_origin_read_headers_are_offered(client):
    response = client.get("/v1/session", headers={"Origin": OTHER_ORIGIN})
    assert "access-control-allow-origin" not in response.headers
    preflight = client.options(
        "/v1/session",
        headers={"Origin": OTHER_ORIGIN, "Access-Control-Request-Method": "DELETE"},
    )
    assert "access-control-allow-origin" not in preflight.headers


def test_error_bodies_follow_the_v1_error_contract(client):
    schema = json.loads(ERROR_SCHEMA.read_text(encoding="utf-8"))
    allowed = set(schema["properties"]["code"]["enum"])
    responses = [
        client.get("/v1/session"),
        client.post("/v1/_probe/ingest"),
        client.post("/v1/session", json={}, headers={"Origin": OTHER_ORIGIN}),
        client.post("/v1/session", content=b"{}", headers={"Origin": ORIGIN}),
    ]
    for response in responses:
        body = response.json()
        assert set(body) == set(schema["required"])
        assert body["code"] in allowed
        assert str(UUID(body["request_id"])) == body["request_id"]


def test_csrf_token_for_a_foreign_session_is_not_accepted_format_wise(client):
    # Without a session the CSRF header is irrelevant: the request is anonymous.
    response = client.delete(
        "/v1/session",
        headers={"Origin": ORIGIN, "X-CSRF-Token": csrf_token(new_token())},
    )
    assert_uniform_unauthenticated(response)


SECRET = "synthetic-secret-value-in-exception"


def test_unexpected_error_returns_the_contract_500_without_leaking(
    probe_app, stub_session_factory, caplog, capfd
):
    app = probe_app(session_factory=stub_session_factory)

    async def boom():
        raise RuntimeError(SECRET)

    app.add_api_route("/v1/_probe/boom", boom, methods=["GET"])
    caplog.set_level(logging.DEBUG)
    with TestClient(app, base_url="https://dashboard.test") as client:
        # The default client re-raises server errors; the middleware must not.
        response = client.get("/v1/_probe/boom")
    assert response.status_code == 500
    body = response.json()
    assert set(body) == {"code", "request_id"}
    assert body["code"] == "temporarily_unavailable"
    assert body["request_id"] == response.headers["x-request-id"]
    UUID(body["request_id"])
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    captured = capfd.readouterr()
    for text in (caplog.text, captured.out, captured.err):
        assert SECRET not in text
        assert "Traceback" not in text
    assert "type=RuntimeError" in caplog.text
    assert body["request_id"] in caplog.text


def test_error_after_the_response_started_is_closed_without_a_second_response():
    import asyncio

    from app.api.http import UnhandledErrorMiddleware

    async def failing(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        raise RuntimeError(SECRET)

    sent = []

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "headers": [], "state": {"request_id": str(uuid4())}}
    asyncio.run(UnhandledErrorMiddleware(failing)(scope, None, send))
    assert [message["type"] for message in sent] == ["http.response.start"]


def test_trusted_host_is_enforced_with_the_contract_body(client):
    for host in (
        "attacker.test",
        "dashboard.test.attacker.test",
        "",
        "dashboard.test@attacker.test",
    ):
        response = client.get("/v1/session", headers={"Host": host})
        assert response.status_code == 403
        body = response.json()
        assert set(body) == {"code", "request_id"}
        assert body["code"] == "forbidden"
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-request-id"] == body["request_id"]
    # An allowed host, with any case or port, reaches the application.
    for host in ("dashboard.test", "Dashboard.TEST", "dashboard.test:8443"):
        response = client.get("/v1/session", headers={"Host": host})
        assert response.status_code == 401


def test_forwarded_headers_do_not_change_the_checked_host(client):
    response = client.get(
        "/v1/session",
        headers={
            "Host": "attacker.test",
            "X-Forwarded-Host": "dashboard.test",
            "Forwarded": "host=dashboard.test",
        },
    )
    assert response.status_code == 403


def test_explicit_allowed_hosts_are_used(
    probe_app, auth_settings, stub_session_factory
):
    settings = auth_settings(allowed_hosts=frozenset({"api.dashboard.test", "::1"}))
    app = probe_app(settings=settings, session_factory=stub_session_factory)
    with TestClient(app, raise_server_exceptions=False) as client:
        ok = client.get("/v1/session", headers={"Host": "api.dashboard.test"})
        assert ok.status_code == 401
        ipv6 = client.get("/v1/session", headers={"Host": "[::1]:8000"})
        assert ipv6.status_code == 401
        refused = client.get("/v1/session", headers={"Host": "dashboard.test"})
        assert refused.status_code == 403
