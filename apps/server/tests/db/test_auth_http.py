"""Dashboard sessions and ingest keys end to end against disposable PostgreSQL.

The application runs as a runtime role with only the documented grants. A second
connection as the schema owner seeds data and inspects what was stored.
"""

import asyncio
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from argon2 import PasswordHasher, Type
from fastapi.testclient import TestClient
from sqlalchemy import pool
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app import cli
from app.core.authorization import Role
from app.core.sessions import (
    THROTTLE_ADDRESS_CONTEXT,
    THROTTLE_DEVICE_CONTEXT,
    THROTTLE_USER_CONTEXT,
    address_scope,
    csrf_token,
    throttle_key,
)

# Synthetic values for tests only.
ORIGIN = "https://dashboard.test"
OTHER_ORIGIN = "https://attacker.test"
PASSWORD = "synthetic-passphrase-0001"
WRONG = "synthetic-wrong-attempt-0002"
RUNTIME_SECRET = "ci-only-not-secret"
COOKIE = "__Host-noinxtrace_session"
DEVICE_COOKIE = "__Host-noinxtrace_device"
HASHER = PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1, type=Type.ID)

# Mirrors the runtime grants in apps/server/app/db/README.md.
RUNTIME_GRANTS = """
GRANT USAGE ON SCHEMA public TO {role};
GRANT SELECT ON public.projects TO {role};
GRANT SELECT, INSERT, UPDATE ON public.traces TO {role};
GRANT SELECT, INSERT ON public.spans TO {role};
GRANT SELECT ON public.prices TO {role};
GRANT SELECT, INSERT ON public.usage_estimates TO {role};
GRANT SELECT, INSERT, UPDATE ON public.ingest_keys TO {role};
GRANT SELECT ON public.principals, public.memberships TO {role};
GRANT UPDATE (password_hash) ON public.principals TO {role};
GRANT SELECT, INSERT, UPDATE, DELETE ON public.sessions TO {role};
GRANT SELECT, INSERT, UPDATE, DELETE ON public.auth_throttles TO {role}
"""

_addresses = count(10)


def run(coroutine):
    return asyncio.run(coroutine)


async def _execute(url, statement, params=None, *, fetch=False):
    engine = create_async_engine(url, poolclass=pool.NullPool, hide_parameters=True)
    try:
        async with engine.begin() as connection:
            result = await connection.execute(sa.text(statement), params or {})
            return [tuple(row) for row in result] if fetch else None
    finally:
        await engine.dispose()


@pytest.fixture(scope="module")
def auth_database(test_server_url):
    name = f"noinxtrace_test_{uuid4().hex}"
    role = f"noinxtrace_rt_{uuid4().hex[:12]}"
    owner = test_server_url.set(database=name)
    runtime = owner.set(username=role, password=RUNTIME_SECRET)

    async def admin(statement):
        engine = create_async_engine(
            test_server_url, isolation_level="AUTOCOMMIT", poolclass=pool.NullPool
        )
        try:
            async with engine.connect() as connection:
                await connection.exec_driver_sql(statement)
        finally:
            await engine.dispose()

    run(admin(f"CREATE DATABASE {name} TEMPLATE template0"))
    run(admin(f"CREATE ROLE {role} LOGIN PASSWORD '{RUNTIME_SECRET}'"))
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv(
                "NOINXTRACE_DATABASE_URL", owner.render_as_string(hide_password=False)
            )
            command.upgrade(
                Config(Path(__file__).resolve().parents[2] / "alembic.ini"), "head"
            )
        for grant in RUNTIME_GRANTS.format(role=role).split(";"):
            if grant.strip():
                run(_execute(owner, grant))
        yield SimpleNamespace(owner=owner, runtime=runtime, role=role)
    finally:
        run(admin(f"DROP DATABASE IF EXISTS {name}"))
        run(admin(f"DROP ROLE IF EXISTS {role}"))


@dataclass
class World:
    owner: object
    project_a: UUID
    project_b: UUID
    users: dict[str, str]

    def query(self, statement, **params):
        return run(_execute(self.owner, statement, params, fetch=True))

    def execute(self, statement, **params):
        run(_execute(self.owner, statement, params))


@pytest.fixture
def world(auth_database):
    tag = uuid4().hex[:10]
    project_a, project_b = uuid4(), uuid4()
    password_hash = HASHER.hash(PASSWORD)
    users = {
        label: f"{label}-{tag}"
        for label in (
            "admin-a",
            "operator-a",
            "viewer-a",
            "admin-b",
            "outsider",
            "multi",
            "disabled",
        )
    }
    grants = {
        "admin-a": [(project_a, "admin")],
        "operator-a": [(project_a, "operator")],
        "viewer-a": [(project_a, "viewer")],
        "admin-b": [(project_b, "admin")],
        "multi": [(project_a, "viewer"), (project_b, "admin")],
        "disabled": [(project_a, "admin")],
    }

    async def seed():
        engine = create_async_engine(
            auth_database.owner, poolclass=pool.NullPool, hide_parameters=True
        )
        try:
            async with engine.begin() as connection:
                for project_id, label in ((project_a, "A"), (project_b, "B")):
                    await connection.execute(
                        sa.text("INSERT INTO projects (id, name) VALUES (:i, :n)"),
                        {"i": project_id, "n": f"Synthetic {label} {tag}"},
                    )
                for label, username in users.items():
                    principal_id = uuid4()
                    await connection.execute(
                        sa.text(
                            "INSERT INTO principals (id, username, password_hash,"
                            " created_at, disabled_at) VALUES (:i, :u, :h, now(),"
                            " CASE WHEN :d THEN now() END)"
                        ),
                        {
                            "i": principal_id,
                            "u": username,
                            "h": password_hash,
                            "d": label == "disabled",
                        },
                    )
                    for project_id, role in grants.get(label, []):
                        await connection.execute(
                            sa.text(
                                "INSERT INTO memberships (principal_id, project_id,"
                                " role, created_at) VALUES (:p, :j, :r, now())"
                            ),
                            {"p": principal_id, "j": project_id, "r": role},
                        )
        finally:
            await engine.dispose()

    run(seed())
    return World(auth_database.owner, project_a, project_b, users)


@pytest.fixture
def make_client(auth_database, probe_app, auth_settings):
    stack = ExitStack()

    def build(*, address=None, **settings):
        engine = create_async_engine(auth_database.runtime, hide_parameters=True)
        app = probe_app(settings=auth_settings(**settings), engine=engine)
        address = address or f"203.0.113.{next(_addresses)}"
        return stack.enter_context(
            TestClient(
                app,
                base_url="https://dashboard.test",
                raise_server_exceptions=False,
                client=(address, 50000),
            )
        )

    with stack:
        yield build


def login(client, username, password=PASSWORD, *, origin=ORIGIN):
    headers = {"Origin": origin} if origin else {}
    return client.post(
        "/v1/session",
        json={"username": username, "password": password},
        headers=headers,
    )


def signed_in(client, username):
    response = login(client, username)
    assert response.status_code == 200, response.text
    return response.json()["csrf_token"]


def write_headers(csrf):
    return {"Origin": ORIGIN, "X-CSRF-Token": csrf}


def unauthenticated_body(response):
    assert response.status_code == 401
    body = response.json()
    assert body["code"] == "unauthenticated"
    return {key: value for key, value in body.items() if key != "request_id"}


def create_key(client, csrf, project_id):
    response = client.post(
        f"/v1/projects/{project_id}/ingest-keys", headers=write_headers(csrf)
    )
    assert response.status_code == 201, response.text
    return response.json()


def probe(client, key):
    return client.post("/v1/_probe/ingest", headers={"Authorization": f"Bearer {key}"})


def jar_token(client):
    return client.cookies.get(COOKIE)


# --- Login, cookie and session -------------------------------------------------


def test_login_issues_a_hardened_server_side_session(make_client, world):
    client = make_client()
    response = login(client, world.users["admin-a"])
    assert response.status_code == 200
    payload = response.json()
    assert payload["principal"]["username"] == world.users["admin-a"]
    assert [item["role"] for item in payload["memberships"]] == ["admin"]
    assert payload["memberships"][0]["project_id"] == str(world.project_a)
    assert response.headers["cache-control"] == "no-store"
    token = jar_token(client)
    raw = response.headers["set-cookie"]
    assert raw.startswith(f"{COOKIE}={token}")
    attributes = {part.strip().lower() for part in raw.split(";")[1:]}
    assert {"httponly", "secure", "samesite=strict", "path=/"} <= attributes
    assert "max-age=28800" in attributes
    assert not any(part.startswith("domain") for part in attributes)
    assert token not in response.text
    assert payload["csrf_token"] == csrf_token(token)
    assert payload["csrf_token"] != token

    rows = world.query(
        "SELECT token_digest FROM sessions WHERE principal_id = (SELECT id FROM"
        " principals WHERE username = :u)",
        u=world.users["admin-a"],
    )
    assert len(rows) == 1
    assert token.encode() not in bytes(rows[0][0])
    assert token not in repr(world.query("SELECT * FROM sessions"))
    current = client.get("/v1/session")
    assert current.status_code == 200
    assert current.json()["csrf_token"] == payload["csrf_token"]


def test_every_credential_failure_is_the_same_401(make_client, world):
    client = make_client()
    attempts = [
        (world.users["admin-a"], WRONG),
        ("nobody-" + uuid4().hex[:6], PASSWORD),
        (world.users["disabled"], PASSWORD),
        ("x", PASSWORD),
        ("not a valid name!", PASSWORD),
        (world.users["admin-a"], ""),
        (world.users["admin-a"].upper() + " ", WRONG),
    ]
    bodies = []
    for username, password in attempts:
        response = login(client, username, password)
        bodies.append(unauthenticated_body(response))
        assert "set-cookie" not in response.headers
        assert response.headers["cache-control"] == "no-store"
    assert all(body == bodies[0] for body in bodies)


def test_username_is_case_insensitive_and_trimmed(make_client, world):
    client = make_client()
    response = login(client, f"  {world.users['viewer-a'].upper()} ")
    assert response.status_code == 200


def test_logout_revokes_the_session_on_the_server(make_client, world):
    client = make_client()
    csrf = signed_in(client, world.users["admin-a"])
    token = jar_token(client)
    out = client.delete("/v1/session", headers=write_headers(csrf))
    assert out.status_code == 204
    cleared = out.headers["set-cookie"].lower()
    assert "max-age=0" in cleared and "httponly" in cleared and "secure" in cleared
    assert out.headers["cache-control"] == "no-store"
    assert world.query("SELECT 1 FROM sessions WHERE revoked_at IS NOT NULL")

    # A replayed copy of the cookie is rejected: revocation is server-side.
    replay = make_client()
    replay.cookies.set(COOKIE, token)
    assert unauthenticated_body(replay.get("/v1/session"))
    assert unauthenticated_body(replay.get(f"/v1/projects/{world.project_a}"))
    # Navigating back with the original client has no cookie left either.
    assert unauthenticated_body(client.get("/v1/session"))


def test_logout_with_a_dead_session_stays_401(make_client, world):
    client = make_client()
    csrf = signed_in(client, world.users["admin-a"])
    token = jar_token(client)
    assert client.delete("/v1/session", headers=write_headers(csrf)).status_code == 204
    again = make_client()
    again.cookies.set(COOKIE, token)
    response = again.delete("/v1/session", headers=write_headers(csrf))
    assert unauthenticated_body(response)


def test_idle_and_absolute_expiry_end_the_session(make_client, world):
    idle, absolute = make_client(), make_client()
    signed_in(idle, world.users["viewer-a"])
    signed_in(absolute, world.users["operator-a"])
    world.execute(
        "UPDATE sessions SET last_seen_at = now() - interval '31 minutes' WHERE"
        " principal_id = (SELECT id FROM principals WHERE username = :u)",
        u=world.users["viewer-a"],
    )
    world.execute(
        "UPDATE sessions SET created_at = now() - interval '9 hours', expires_at ="
        " now() - interval '1 second' WHERE principal_id = (SELECT id FROM"
        " principals WHERE username = :u)",
        u=world.users["operator-a"],
    )
    assert unauthenticated_body(idle.get("/v1/session"))
    assert unauthenticated_body(absolute.get("/v1/session"))


def test_activity_extends_the_idle_window_but_not_the_absolute_one(make_client, world):
    client = make_client()
    signed_in(client, world.users["viewer-a"])
    world.execute(
        "UPDATE sessions SET last_seen_at = now() - interval '29 minutes' WHERE"
        " principal_id = (SELECT id FROM principals WHERE username = :u)",
        u=world.users["viewer-a"],
    )
    assert client.get("/v1/session").status_code == 200
    seen = world.query(
        "SELECT now() - last_seen_at < interval '1 minute', expires_at - created_at"
        " FROM sessions WHERE principal_id = (SELECT id FROM principals WHERE"
        " username = :u)",
        u=world.users["viewer-a"],
    )[0]
    assert seen[0] is True
    assert seen[1].total_seconds() == 28800


def test_a_disabled_account_loses_its_live_session(make_client, world):
    client = make_client()
    signed_in(client, world.users["operator-a"])
    world.execute(
        "UPDATE principals SET disabled_at = now() WHERE username = :u",
        u=world.users["operator-a"],
    )
    assert unauthenticated_body(client.get("/v1/session"))


def test_login_replaces_the_presented_session(make_client, world):
    client = make_client()
    signed_in(client, world.users["admin-a"])
    first = jar_token(client)
    signed_in(client, world.users["admin-a"])
    assert first != jar_token(client)
    stale = make_client()
    stale.cookies.set(COOKIE, first)
    assert unauthenticated_body(stale.get("/v1/session"))
    assert client.get("/v1/session").status_code == 200


def test_live_sessions_per_account_are_bounded(make_client, world):
    clients = [make_client(session_max_active=2) for _ in range(3)]
    for client in clients:
        signed_in(client, world.users["viewer-a"])
    statuses = [client.get("/v1/session").status_code for client in clients]
    assert statuses == [401, 200, 200]


def test_membership_changes_apply_to_the_next_request(make_client, world):
    client = make_client()
    signed_in(client, world.users["operator-a"])
    assert client.get(f"/v1/projects/{world.project_a}").status_code == 200
    world.execute(
        "DELETE FROM memberships WHERE principal_id = (SELECT id FROM principals"
        " WHERE username = :u)",
        u=world.users["operator-a"],
    )
    assert client.get(f"/v1/projects/{world.project_a}").status_code == 403


def test_password_hash_is_upgraded_when_parameters_change(make_client, world):
    weak = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1, type=Type.ID)
    world.execute(
        "UPDATE principals SET password_hash = :h WHERE username = :u",
        h=weak.hash(PASSWORD),
        u=world.users["viewer-a"],
    )
    client = make_client()
    assert login(client, world.users["viewer-a"]).status_code == 200
    stored = world.query(
        "SELECT password_hash FROM principals WHERE username = :u",
        u=world.users["viewer-a"],
    )[0][0]
    assert "m=19456,t=2,p=1" in stored
    assert PASSWORD not in stored
    assert login(make_client(), world.users["viewer-a"]).status_code == 200


# --- Origin and CSRF ------------------------------------------------------------


def test_state_changing_dashboard_requests_need_origin_and_csrf(make_client, world):
    client = make_client()
    csrf = signed_in(client, world.users["admin-a"])
    other = make_client()
    other_csrf = signed_in(other, world.users["admin-a"])
    url = f"/v1/projects/{world.project_a}/ingest-keys"
    bad = [
        {},
        {"Origin": ORIGIN},
        {"X-CSRF-Token": csrf},
        {"Origin": OTHER_ORIGIN, "X-CSRF-Token": csrf},
        {"Origin": "null", "X-CSRF-Token": csrf},
        {"Origin": ORIGIN, "X-CSRF-Token": csrf + "x"},
        {"Origin": ORIGIN, "X-CSRF-Token": other_csrf},
        {"Origin": ORIGIN, "X-CSRF-Token": ""},
        {"Origin": ORIGIN, "X-CSRF-Token": jar_token(client)},
    ]
    for headers in bad:
        response = client.post(url, headers=headers)
        assert response.status_code == 403, headers
        assert response.json()["code"] == "forbidden"
    keys = world.query(
        "SELECT count(*) FROM ingest_keys WHERE project_id = :p", p=world.project_a
    )
    assert keys[0][0] == 0
    # Logout is state-changing too.
    foreign_logout = client.delete("/v1/session", headers={"Origin": OTHER_ORIGIN})
    assert foreign_logout.status_code == 403
    assert client.get("/v1/session").status_code == 200
    assert client.post(url, headers=write_headers(csrf)).status_code == 201


def test_safe_requests_do_not_need_a_csrf_token(make_client, world):
    client = make_client()
    signed_in(client, world.users["admin-a"])
    assert client.get(f"/v1/projects/{world.project_a}/ingest-keys").status_code == 200


def test_login_from_a_foreign_origin_creates_no_session(make_client, world):
    client = make_client()
    before = world.query("SELECT count(*) FROM sessions")[0][0]
    for origin in (OTHER_ORIGIN, None):
        response = login(client, world.users["admin-a"], origin=origin)
        assert response.status_code == 403
        assert "set-cookie" not in response.headers
    assert world.query("SELECT count(*) FROM sessions")[0][0] == before


# --- Login limits ---------------------------------------------------------------


def test_repeated_failures_lock_the_account_and_unknown_names_alike(make_client, world):
    client = make_client(login_max_failures=3)
    ghost = "ghost-" + uuid4().hex[:8]
    for name in (world.users["admin-a"], ghost):
        statuses = [login(client, name, WRONG).status_code for _ in range(3)]
        assert statuses == [401, 401, 401]
        locked = login(client, name, PASSWORD)
        assert locked.status_code == 429
        assert locked.json()["code"] == "rate_limited"
        assert 1 <= int(locked.headers["retry-after"]) <= 900
        assert "set-cookie" not in locked.headers
    # Another account from the same client is not locked.
    assert login(client, world.users["viewer-a"]).status_code == 200


def test_lockout_ends_and_a_success_clears_the_counter(make_client, world):
    client = make_client(login_max_failures=3)
    name = world.users["operator-a"]
    key = throttle_key(THROTTLE_USER_CONTEXT, name)
    for _ in range(3):
        login(client, name, WRONG)
    assert login(client, name, PASSWORD).status_code == 429
    world.execute(
        "UPDATE auth_throttles SET locked_until = now() - interval '1 second'"
        " WHERE key_digest = :k",
        k=key,
    )
    assert login(client, name, PASSWORD).status_code == 200
    # The counter restarted: two more failures do not lock again.
    for _ in range(2):
        assert login(client, name, WRONG).status_code == 401
    assert login(client, name, PASSWORD).status_code == 200
    rows = world.query(
        "SELECT count(*) FROM auth_throttles WHERE key_digest = :k", k=key
    )
    assert rows[0][0] == 0


def test_one_address_cannot_spray_many_accounts(make_client, world):
    address = f"198.51.100.{next(_addresses)}"
    client = make_client(address=address, login_max_failures_per_address=4)
    names = [f"spray-{i}-{uuid4().hex[:6]}" for i in range(4)]
    assert [login(client, n, WRONG).status_code for n in names] == [401] * 4
    assert login(client, world.users["admin-a"], PASSWORD).status_code == 429
    elsewhere = make_client(address=f"198.51.100.{next(_addresses)}")
    assert login(elsewhere, world.users["admin-a"], PASSWORD).status_code == 200
    key = throttle_key(THROTTLE_ADDRESS_CONTEXT, address_scope(address))
    locked = world.query(
        "SELECT locked_until IS NOT NULL FROM auth_throttles WHERE key_digest = :k",
        k=key,
    )
    assert locked == [(True,)]


def test_a_blocked_address_cannot_lock_accounts(make_client, world):
    address = f"198.51.100.{next(_addresses)}"
    client = make_client(address=address, login_max_failures_per_address=2)
    for _ in range(2):
        login(client, f"filler-{uuid4().hex[:6]}", WRONG)
    victim = world.users["viewer-a"]
    assert [login(client, victim, WRONG).status_code for _ in range(8)] == [429] * 8
    elsewhere = make_client(address=f"198.51.100.{next(_addresses)}")
    assert login(elsewhere, victim, PASSWORD).status_code == 200


def test_a_successful_login_still_counts_against_the_address_budget(make_client, world):
    address = f"198.51.100.{next(_addresses)}"
    client = make_client(address=address, login_max_failures_per_address=3)
    for _ in range(3):
        client.cookies.clear()  # a new browser each time
        assert login(client, world.users["viewer-a"]).status_code == 200
    client.cookies.clear()
    assert login(client, world.users["viewer-a"]).status_code == 429
    key = throttle_key(THROTTLE_ADDRESS_CONTEXT, address_scope(address))
    assert world.query(
        "SELECT failures FROM auth_throttles WHERE key_digest = :k", k=key
    ) == [(4,)]


def test_stale_throttle_rows_are_pruned_by_failed_logins_too(make_client, world):
    stale, fresh = os.urandom(32), os.urandom(32)
    for key, age in ((stale, timedelta(days=3)), (fresh, timedelta(hours=1))):
        world.execute(
            "INSERT INTO auth_throttles (key_digest, failures, window_started_at,"
            " updated_at) VALUES (:k, 1, now(), :t)",
            k=key,
            t=datetime.now(UTC) - age,
        )
    client = make_client()
    assert login(client, world.users["admin-a"], WRONG).status_code == 401
    left = {
        row[0]
        for row in world.query(
            "SELECT key_digest FROM auth_throttles WHERE key_digest IN (:a, :b)",
            a=stale,
            b=fresh,
        )
    }
    assert left == {fresh}


# --- Device cookie --------------------------------------------------------------


def _failures(world, context, value):
    rows = world.query(
        "SELECT failures FROM auth_throttles WHERE key_digest = :k",
        k=throttle_key(context, value),
    )
    return rows[0][0] if rows else 0


def _with_device(make_client, address, value, **limits):
    client = make_client(address=address, **limits)
    client.cookies.set(DEVICE_COOKIE, value)
    return client


def test_a_known_device_signs_in_while_the_shared_budgets_are_exhausted(
    make_client, world
):
    address = f"198.51.100.{next(_addresses)}"
    limits = {"login_max_failures": 3, "login_max_failures_per_address": 6}
    name, other = world.users["admin-a"], world.users["viewer-a"]

    known = make_client(address=address, **limits)
    csrf = signed_in(known, name)
    first = known.cookies.get(DEVICE_COOKIE)
    assert known.delete("/v1/session", headers=write_headers(csrf)).status_code == 204
    # Logout ends the session and keeps the device cookie.
    assert known.cookies.get(COOKIE) is None
    assert known.cookies.get(DEVICE_COOKIE) == first

    # Anonymous attempts use up the account budget, then the address budget.
    anonymous = make_client(address=address, **limits)
    assert [login(anonymous, name, WRONG).status_code for _ in range(4)] == [
        401,
        401,
        401,
        429,
    ]
    spray = [
        login(anonymous, f"ghost-{uuid4().hex[:8]}", WRONG).status_code
        for _ in range(3)
    ]
    assert spray[-1] == 429
    newcomer = make_client(address=address, **limits)
    assert login(newcomer, name).status_code == 429
    assert login(newcomer, other).status_code == 429

    # A copy of the cookie does nothing for another username.
    thief = _with_device(make_client, address, first, **limits)
    assert login(thief, other).status_code == 429
    assert "set-cookie" not in login(thief, other).headers

    before = _failures(world, THROTTLE_USER_CONTEXT, name)
    address_before = _failures(world, THROTTLE_ADDRESS_CONTEXT, address_scope(address))
    again = login(known, name)
    assert again.status_code == 200
    second = known.cookies.get(DEVICE_COOKIE)
    assert second != first
    # Neither shared counter moved.
    assert _failures(world, THROTTLE_USER_CONTEXT, name) == before
    assert (
        _failures(world, THROTTLE_ADDRESS_CONTEXT, address_scope(address))
        == address_before
    )
    assert login(newcomer, name).status_code == 429


def test_a_device_cookie_is_set_for_90_days_and_never_authenticates(make_client, world):
    client = make_client()
    response = login(client, world.users["viewer-a"])
    session_cookie, device = response.headers.get_list("set-cookie")
    assert session_cookie.startswith(f"{COOKIE}=")
    assert device.startswith(f"{DEVICE_COOKIE}=v1.")
    attributes = {part.strip().lower() for part in device.split(";")[1:]}
    assert attributes == {
        "httponly",
        "secure",
        "samesite=strict",
        "path=/",
        "max-age=7776000",
    }

    value = client.cookies.get(DEVICE_COOKIE)
    for name in (DEVICE_COOKIE, COOKIE):
        holder = make_client()
        holder.cookies.set(name, value)
        unauthenticated_body(holder.get("/v1/session"))


def test_a_spent_device_budget_is_throttled_without_extra_guesses(make_client, world):
    name = world.users["operator-a"]
    client = make_client(login_max_failures=3)
    assert login(client, name).status_code == 200
    value = client.cookies.get(DEVICE_COOKIE)
    nonce = value.split(".")[1]

    with ThreadPoolExecutor(max_workers=12) as executor:
        results = list(executor.map(lambda _: login(client, name, WRONG), range(12)))
    assert sorted(r.status_code for r in results) == [401] * 3 + [429] * 9
    locked = login(client, name, PASSWORD)
    assert locked.status_code == 429
    assert 1 <= int(locked.headers["retry-after"]) <= 900
    assert "set-cookie" not in locked.headers
    # The same cookie from another address gets no other budget.
    moved = _with_device(
        make_client, f"198.51.100.{next(_addresses)}", value, login_max_failures=3
    )
    assert login(moved, name).status_code == 429
    assert _failures(world, THROTTLE_USER_CONTEXT, name) == 0
    assert _failures(world, THROTTLE_DEVICE_CONTEXT, nonce) == 4
    # The account is not locked for other browsers.
    assert login(make_client(login_max_failures=3), name).status_code == 200


@pytest.mark.parametrize("value", ["", "v1.x", "v1." + "A" * 4000])
def test_an_unusable_device_cookie_counts_like_none(make_client, world, value):
    address = f"198.51.100.{next(_addresses)}"
    name = f"ghost-{uuid4().hex[:8]}"
    client = _with_device(make_client, address, value, login_max_failures=3)
    assert login(client, name, WRONG).status_code == 401
    assert _failures(world, THROTTLE_USER_CONTEXT, name) == 1
    assert _failures(world, THROTTLE_ADDRESS_CONTEXT, address_scope(address)) == 1


def _after_verify(client, action):
    """Run ``action`` once, right after the next password check succeeds."""
    passwords = client.app.state.context.passwords
    verify = passwords.verify

    async def hooked(stored, password):
        outcome = await verify(stored, password)
        passwords.verify = verify
        await asyncio.to_thread(action)
        return outcome

    passwords.verify = hooked


def _session_count(world, name):
    return world.query(
        "SELECT count(*) FROM sessions s JOIN principals p ON p.id = s.principal_id"
        " WHERE p.username = :u",
        u=name,
    )[0][0]


def test_a_password_reset_during_login_cancels_the_new_session(make_client, world):
    client = make_client()
    name = world.users["viewer-a"]
    _after_verify(
        client,
        lambda: world.execute(
            "UPDATE principals SET password_hash = :h WHERE username = :u",
            h=HASHER.hash("synthetic-replacement-0003"),
            u=name,
        ),
    )
    response = login(client, name)
    assert unauthenticated_body(response)
    assert "set-cookie" not in response.headers
    assert _session_count(world, name) == 0


def test_disabling_an_account_during_login_cancels_the_new_session(make_client, world):
    client = make_client()
    name = world.users["viewer-a"]
    _after_verify(
        client,
        lambda: world.execute(
            "UPDATE principals SET disabled_at = now() WHERE username = :u", u=name
        ),
    )
    assert unauthenticated_body(login(client, name))
    assert _session_count(world, name) == 0


def test_parallel_guesses_cannot_exceed_the_limit(make_client, world):
    client = make_client(login_max_failures=3)
    name = world.users["admin-a"]
    with ThreadPoolExecutor(max_workers=12) as executor:
        results = list(executor.map(lambda _: login(client, name, WRONG), range(12)))
    codes = sorted(response.status_code for response in results)
    assert codes == [401] * 3 + [429] * 9
    assert login(client, name, PASSWORD).status_code == 429


def test_throttle_rows_hold_digests_not_names_or_addresses(make_client, world):
    client = make_client(address="203.0.113.250")
    login(client, world.users["admin-a"], WRONG)
    dump = repr(world.query("SELECT * FROM auth_throttles"))
    assert world.users["admin-a"] not in dump
    assert "203.0.113.250" not in dump


# --- Credential separation ------------------------------------------------------


def test_ingest_keys_and_sessions_work_only_on_their_own_surface(make_client, world):
    admin = make_client()
    csrf = signed_in(admin, world.users["admin-a"])
    key = create_key(admin, csrf, world.project_a)["key"]
    session_token = jar_token(admin)

    sdk = make_client()
    accepted = probe(sdk, key)
    assert accepted.status_code == 200
    assert accepted.json() == {"project_id": str(world.project_a)}
    assert "set-cookie" not in accepted.headers

    rejected = []
    # An ingest key does not open the dashboard, as a header or as a cookie.
    bearer = {"Authorization": f"Bearer {key}"}
    for path in ("/v1/session", f"/v1/projects/{world.project_a}"):
        rejected.append(unauthenticated_body(sdk.get(path, headers=bearer)))
    stray = make_client()
    stray.cookies.set(COOKIE, key)
    rejected.append(unauthenticated_body(stray.get("/v1/session")))
    # A dashboard session does not append spans, as a cookie or as a bearer value.
    rejected.append(unauthenticated_body(admin.post("/v1/_probe/ingest")))
    rejected.append(unauthenticated_body(probe(sdk, session_token)))
    rejected.append(unauthenticated_body(probe(sdk, csrf)))
    assert all(body == rejected[0] for body in rejected)


def test_the_project_comes_from_the_key_and_nothing_else(make_client, world):
    admin_a, admin_b = make_client(), make_client()
    csrf_a = signed_in(admin_a, world.users["admin-a"])
    csrf_b = signed_in(admin_b, world.users["admin-b"])
    key_a = create_key(admin_a, csrf_a, world.project_a)
    key_b = create_key(admin_b, csrf_b, world.project_b)
    sdk = make_client()
    got_a = sdk.post(
        "/v1/_probe/ingest",
        headers={
            "Authorization": f"Bearer {key_a['key']}",
            "X-Project-Id": str(world.project_b),
        },
        params={"project_id": str(world.project_b)},
    )
    assert got_a.json()["project_id"] == str(world.project_a)
    assert probe(sdk, key_b["key"]).json()["project_id"] == str(world.project_b)


def test_revoked_rotated_and_expired_keys_stop_at_the_next_request(make_client, world):
    admin = make_client()
    csrf = signed_in(admin, world.users["admin-a"])
    sdk = make_client()
    url = f"/v1/projects/{world.project_a}/ingest-keys"

    revoked = create_key(admin, csrf, world.project_a)
    assert probe(sdk, revoked["key"]).status_code == 200
    revoke_url = f"{url}/{revoked['public_id']}/revoke"
    response = admin.post(revoke_url, headers=write_headers(csrf))
    assert response.status_code == 200
    assert response.json()["revoked_at"] is not None
    assert "key" not in response.json()
    assert unauthenticated_body(probe(sdk, revoked["key"]))
    again = admin.post(revoke_url, headers=write_headers(csrf))
    assert again.json()["revoked_at"] == response.json()["revoked_at"]

    old = create_key(admin, csrf, world.project_a)
    rotate_url = f"{url}/{old['public_id']}/rotate"
    rotated = admin.post(
        rotate_url, json={"overlap_seconds": 0}, headers=write_headers(csrf)
    )
    assert rotated.status_code == 201
    assert rotated.headers["cache-control"] == "no-store"
    assert probe(sdk, rotated.json()["key"]).status_code == 200
    assert unauthenticated_body(probe(sdk, old["key"]))
    twice = admin.post(rotate_url, headers=write_headers(csrf))
    assert twice.status_code == 409

    short = create_key(admin, csrf, world.project_a)
    world.execute(
        "UPDATE ingest_keys SET expires_at = now() - interval '1 second'"
        " WHERE public_id = :k",
        k=short["public_id"],
    )
    assert unauthenticated_body(probe(sdk, short["key"]))


def test_a_past_expiry_or_malformed_body_is_rejected(make_client, world):
    admin = make_client()
    csrf = signed_in(admin, world.users["admin-a"])
    url = f"/v1/projects/{world.project_a}/ingest-keys"
    for body in (
        {"expires_at": "2001-01-01T00:00:00Z"},
        {"expires_at": "not-a-date"},
        {"expires_at": "2099-01-01T00:00:00"},
        {"extra": 1},
    ):
        response = admin.post(url, json=body, headers=write_headers(csrf))
        assert response.status_code == 400, body
        assert response.json()["code"] == "malformed_json"
    future = {"expires_at": "2099-01-01T00:00:00Z"}
    ok = admin.post(url, json=future, headers=write_headers(csrf))
    assert ok.status_code == 201


def test_key_material_is_returned_once_and_never_stored(make_client, world):
    admin = make_client()
    csrf = signed_in(admin, world.users["admin-a"])
    issued = create_key(admin, csrf, world.project_a)
    assert re.fullmatch(r"nxt_[0-9a-f]{32}_[0-9a-f]{64}", issued["key"])
    secret = issued["key"].rsplit("_", 1)[1]
    assert issued["key"].split("_")[1] == issued["public_id"]
    listing = admin.get(f"/v1/projects/{world.project_a}/ingest-keys")
    assert listing.status_code == 200
    assert listing.headers["cache-control"] == "no-store"
    assert secret not in listing.text
    items = listing.json()["keys"]
    assert all("key" not in item and "digest" not in item for item in items)
    assert issued["public_id"] in {item["public_id"] for item in items}
    dump = repr(world.query("SELECT * FROM ingest_keys")) + repr(
        world.query("SELECT * FROM sessions")
    )
    assert secret not in dump and issued["key"] not in dump


# --- Roles and projects ---------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "keys"), [("viewer-a", 403), ("operator-a", 403), ("admin-a", 200)]
)
def test_the_action_matrix_holds_over_the_routes(make_client, world, label, keys):
    client = make_client()
    csrf = signed_in(client, world.users[label])
    project = f"/v1/projects/{world.project_a}"
    got = client.get(project)
    assert got.status_code == 200
    assert got.json()["role"] == label.split("-")[0]
    assert client.get(f"{project}/ingest-keys").status_code == keys
    create = client.post(f"{project}/ingest-keys", headers=write_headers(csrf))
    assert create.status_code == (201 if keys == 200 else 403)
    if keys == 403:
        assert create.json()["code"] == "forbidden"
        assert "key" not in create.text


def test_foreign_unknown_and_unrelated_projects_all_look_the_same(make_client, world):
    admin_a, admin_b, outsider = make_client(), make_client(), make_client()
    csrf_a = signed_in(admin_a, world.users["admin-a"])
    csrf_b = signed_in(admin_b, world.users["admin-b"])
    signed_in(outsider, world.users["outsider"])
    key_a = create_key(admin_a, csrf_a, world.project_a)
    key_b = create_key(admin_b, csrf_b, world.project_b)
    sdk = make_client()

    seen = set()
    for client in (admin_b, outsider):
        for suffix in ("", "/ingest-keys"):
            response = client.get(f"/v1/projects/{world.project_a}{suffix}")
            seen.add((response.status_code, response.json()["code"]))
    for target in (str(uuid4()), "not-a-uuid"):
        response = admin_b.get(f"/v1/projects/{target}")
        seen.add((response.status_code, response.json()["code"]))
    assert seen == {(403, "forbidden")}

    # Writes against another project's keys fail and change nothing.
    base = f"/v1/projects/{world.project_a}/ingest-keys"
    for action in (f"{key_a['public_id']}/revoke", f"{key_a['public_id']}/rotate", ""):
        response = admin_b.post(
            f"{base}/{action}".rstrip("/"), headers=write_headers(csrf_b)
        )
        assert response.status_code == 403
    # Naming a foreign key under the caller's own project finds nothing either.
    response = admin_a.post(
        f"{base}/{key_b['public_id']}/revoke", headers=write_headers(csrf_a)
    )
    assert response.status_code == 403
    assert set(response.json()) == {"code", "request_id"}
    assert probe(sdk, key_a["key"]).json()["project_id"] == str(world.project_a)
    assert probe(sdk, key_b["key"]).json()["project_id"] == str(world.project_b)
    revoked = world.query(
        "SELECT count(*) FROM ingest_keys WHERE revoked_at IS NOT NULL"
        " AND public_id IN (:a, :b)",
        a=key_a["public_id"],
        b=key_b["public_id"],
    )
    assert revoked[0][0] == 0


def test_one_principal_has_a_separate_role_per_project(make_client, world):
    client = make_client()
    csrf = signed_in(client, world.users["multi"])
    assert client.get(f"/v1/projects/{world.project_a}").json()["role"] == "viewer"
    assert client.get(f"/v1/projects/{world.project_b}").json()["role"] == "admin"
    assert client.get(f"/v1/projects/{world.project_a}/ingest-keys").status_code == 403
    assert client.get(f"/v1/projects/{world.project_b}/ingest-keys").status_code == 200
    created = client.post(
        f"/v1/projects/{world.project_b}/ingest-keys", headers=write_headers(csrf)
    )
    assert created.status_code == 201
    roles = {item["role"] for item in client.get("/v1/session").json()["memberships"]}
    assert roles == {Role.VIEWER.value, Role.ADMIN.value}


# --- Hygiene --------------------------------------------------------------------


def test_logs_and_error_bodies_never_carry_credentials(make_client, world, caplog):
    caplog.set_level(logging.DEBUG)
    client = make_client(login_max_failures=2)
    target = world.users["viewer-a"]
    responses = [login(client, target, WRONG) for _ in range(3)]
    other = make_client()
    name = world.users["admin-a"]
    csrf = signed_in(other, name)
    token = jar_token(other)
    issued = create_key(other, csrf, world.project_a)
    secret = issued["key"].rsplit("_", 1)[1]
    sdk = make_client()
    valid_probe = probe(sdk, issued["key"])
    wrong_key = issued["key"][:-1] + ("1" if issued["key"].endswith("0") else "0")
    wrong_secret = wrong_key.rsplit("_", 1)[1]
    invalid_probe = probe(sdk, wrong_key)
    other.delete("/v1/session", headers=write_headers(csrf))
    assert valid_probe.status_code == 200
    assert invalid_probe.status_code == 401
    markers = (
        PASSWORD,
        WRONG,
        token,
        csrf,
        secret,
        issued["key"],
        wrong_secret,
        wrong_key,
        name,
        target,
    )
    for marker in markers:
        assert marker not in caplog.text
        assert marker not in valid_probe.text
        assert marker not in invalid_probe.text
    for response in responses:
        for marker in (PASSWORD, WRONG, target):
            assert marker not in response.text
    assert "ingest key rejected" in caplog.text
    assert "login throttled" in caplog.text


def test_account_commands_need_the_schema_owner(
    auth_database, world, monkeypatch, capsys
):
    monkeypatch.setenv(
        "NOINXTRACE_DATABASE_URL",
        auth_database.runtime.render_as_string(hide_password=False),
    )
    target = ["--username", world.users["viewer-a"]]
    member = [*target, "--project-id", str(world.project_a)]
    for arguments in (
        ["create-project", "--name", "Denied", "--admin", world.users["admin-a"]],
        ["set-role", *member, "--role", "admin"],
        ["remove-member", *member],
        ["disable-user", *target],
    ):
        assert cli.main(arguments) == 1
        assert "schema owner" in capsys.readouterr().err
    assert world.query(
        "SELECT m.role, p.disabled_at FROM memberships m JOIN principals p"
        " ON p.id = m.principal_id WHERE p.username = :u",
        u=world.users["viewer-a"],
    ) == [("viewer", None)]


def test_the_runtime_role_has_only_the_documented_privileges(auth_database, world):
    async def attempt(statement):
        engine = create_async_engine(
            auth_database.runtime, poolclass=pool.NullPool, hide_parameters=True
        )
        try:
            async with engine.begin() as connection:
                await connection.execute(sa.text(statement))
        finally:
            await engine.dispose()

    name = world.users["viewer-a"]
    denied = [
        (
            "INSERT INTO principals (id, username, password_hash, created_at) VALUES"
            " (gen_random_uuid(), 'sneaky-user', '$argon2id$x', now())"
        ),
        f"UPDATE principals SET username = 'renamed' WHERE username = '{name}'",
        f"UPDATE principals SET disabled_at = NULL WHERE username = '{name}'",
        "DELETE FROM principals",
        (
            "INSERT INTO memberships (principal_id, project_id, role, created_at)"
            f" SELECT id, '{world.project_b}', 'admin', now() FROM principals LIMIT 1"
        ),
        "UPDATE memberships SET role = 'admin'",
        "DELETE FROM memberships",
        "INSERT INTO projects (id, name) VALUES (gen_random_uuid(), 'x')",
        "DELETE FROM ingest_keys",
    ]
    for statement in denied:
        with pytest.raises(DBAPIError) as rejected:
            run(attempt(statement))
        assert rejected.value.orig.sqlstate == "42501", statement
    run(
        attempt(
            "UPDATE principals SET password_hash = password_hash"
            f" WHERE username = '{name}'"
        )
    )
    run(attempt("DELETE FROM sessions WHERE false"))
