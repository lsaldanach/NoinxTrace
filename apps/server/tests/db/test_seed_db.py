"""Drive the synthetic seed through the real ASGI app and PostgreSQL."""

import asyncio
import json
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import NullPool, func, select
from sqlalchemy.ext.asyncio import create_async_engine

from app import seed
from app.core.bootstrap import create_first_administrator
from app.core.passwords import PasswordService
from app.db.models import (
    BrowserSession,
    IngestKey,
    Membership,
    Principal,
    Project,
    Span,
    Trace,
)
from app.db.session import create_session_factory
from app.main import create_app
from app.retention import reconcile_trace, sweep

USERNAME = "synthetic-admin"
PASSWORD = "synthetic seed administrator password"
ORIGIN = seed.DASHBOARD_ORIGIN
HOST = "127.0.0.1"


@contextmanager
def loopback_api(client):
    """Bridge plain HTTP on a loopback port to the ASGI app."""

    class Handler(BaseHTTPRequestHandler):
        def dispatch(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            client.cookies.clear()
            response = client.request(
                self.command, self.path, headers=dict(self.headers), content=body
            )
            self.send_response(response.status_code)
            cookies = response.headers.get_list("set-cookie")
            for cookie in cookies:
                self.send_header("Set-Cookie", cookie)
            self.send_header("Content-Length", str(len(response.content)))
            self.end_headers()
            self.wfile.write(response.content)

        do_GET = do_POST = do_DELETE = dispatch

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer((HOST, 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield f"http://{HOST}:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def stack(migrated_database, auth_settings, peppers):
    settings = auth_settings(allowed_origins=frozenset({ORIGIN}), cookie_secure=False)
    engine = create_async_engine(
        migrated_database, poolclass=NullPool, hide_parameters=True
    )
    sessions = create_session_factory(engine)

    async def prepare():
        await create_first_administrator(
            sessions,
            PasswordService(settings.passwords),
            username=USERNAME,
            password=PASSWORD,
            project_name="Local traces",
        )

    asyncio.run(prepare())
    app = create_app(settings=settings, peppers=peppers, session_factory=sessions)
    try:
        with (
            TestClient(app, base_url=f"http://{HOST}") as client,
            loopback_api(client) as url,
        ):
            yield client, url, sessions
    finally:
        asyncio.run(engine.dispose())


def query(sessions, statement):
    async def run():
        async with sessions() as db:
            return (await db.execute(statement)).all()

    return asyncio.run(run())


def counts(sessions):
    return {
        model.__tablename__: query(sessions, select(func.count()).select_from(model))[
            0
        ][0]
        for model in (Project, Membership, Trace, Span, IngestKey)
    }


def run_main(monkeypatch, capsys, url):
    monkeypatch.setattr(seed.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: USERNAME)
    monkeypatch.setattr(seed.getpass, "getpass", lambda _: PASSWORD)
    status = seed.main(["--api-url", url])
    captured = capsys.readouterr()
    return status, captured.out, captured.err


def test_seed_loads_two_isolated_projects_and_a_second_run_adds_nothing(
    stack, monkeypatch, capsys
):
    client, url, sessions = stack

    status, out, err = run_main(monkeypatch, capsys, url)
    assert (status, err) == (0, "")
    assert out.splitlines()[0] == "Seeded 2 synthetic projects."
    assert out.count("30 spans (30 new, 0 already present)") == 2
    # Nothing secret reaches the terminal.
    for forbidden in ("nxt_", PASSWORD, "Bearer"):
        assert forbidden not in out + err

    first = counts(sessions)
    assert first == {
        "projects": 3,
        "memberships": 3,
        "traces": 12,
        "spans": 60,
        "ingest_keys": 2,
    }
    keys = query(sessions, select(IngestKey.revoked_at, IngestKey.project_id))
    assert all(row[0] is not None for row in keys)
    assert {row[1] for row in keys} == {project.id for project in seed.PROJECTS}
    assert all(
        row[0] is not None for row in query(sessions, select(BrowserSession.revoked_at))
    )

    spans = query(
        sessions,
        select(
            Span.project_id,
            Span.span_id,
            Span.status,
            Span.input_tokens,
            Span.kind,
            Span.input,
        ),
    )
    by_project = {}
    for project_id, span_id, *_ in spans:
        by_project.setdefault(project_id, set()).add(span_id)
    # Both projects hold the very same span identifiers, each in its own scope.
    assert len(by_project) == 2
    first_ids, second_ids = by_project.values()
    assert first_ids == second_ids and len(first_ids) == 30
    assert {row[2] for row in spans} == {"success", "error", "cancelled"}
    models = [row for row in spans if row[4] == "model"]
    assert any(row[3] is None for row in models)
    assert any(row[3] is not None for row in models)
    # The default storage policy keeps states only, never captured text.
    assert {row[5]["state"] for row in models} == {"masked", "omitted"}

    signed_in = client.post(
        "/v1/session",
        headers={"Origin": ORIGIN},
        json={"username": USERNAME, "password": PASSWORD},
    )
    assert signed_in.status_code == 200
    trace_ids, _ = seed.layout()
    names = {}
    for project in seed.PROJECTS:
        listing = client.get("/v1/traces", params={"project_id": str(project.id)})
        assert listing.status_code == 200
        assert len(listing.json()["traces"]) == seed.TRACES_PER_PROJECT
        detail = client.get(
            f"/v1/traces/{trace_ids[0]}", params={"project_id": str(project.id)}
        )
        assert detail.status_code == 200
        body = detail.json()
        names[project.id] = {span["name"] for span in body["spans"]}
        assert body["trace"]["partial"] is False
        assert project.agent in names[project.id]
        failing = trace_ids[project.scenarios.index("error")]
        detail = client.get(
            f"/v1/traces/{failing}", params={"project_id": str(project.id)}
        )
        assert detail.json()["trace"]["error_count"] == 3
    # The same trace identifier shows each project's own spans, never the other's.
    one, two = names.values()
    assert one.isdisjoint(two)

    status, out, err = run_main(monkeypatch, capsys, url)
    assert (status, err) == (0, "")
    assert out.count("(0 new, 30 already present)") == 2
    second = counts(sessions)
    assert second == first | {"ingest_keys": 4}
    assert all(
        row[0] is not None for row in query(sessions, select(IngestKey.revoked_at))
    )


def test_seed_needs_an_existing_administrator_and_creates_nothing_otherwise(stack):
    _, url, sessions = stack
    with pytest.raises(seed.SeedError, match="HTTP 401"):
        seed.seed(url, "someone-else", PASSWORD)
    assert counts(sessions)["projects"] == 1
    assert counts(sessions)["memberships"] == 1


def test_a_wrong_password_creates_no_project_membership_or_key(stack):
    _, url, sessions = stack
    before = counts(sessions)
    with pytest.raises(seed.SeedError, match="HTTP 401"):
        seed.seed(url, USERNAME, "not the password at all")
    assert counts(sessions) == before


@pytest.mark.parametrize("role", ["viewer", "operator", None])
def test_an_account_without_the_admin_role_creates_nothing(stack, auth_settings, role):
    _, url, sessions = stack
    password = "synthetic limited account password"

    async def add_account():
        hashed = await PasswordService(auth_settings().passwords).hash(password)
        project_id = await _first_project(sessions)
        async with sessions() as db, db.begin():
            principal_id = uuid.uuid4()
            now = datetime.now(UTC)
            db.add(
                Principal(
                    id=principal_id,
                    username="synthetic-limited",
                    password_hash=hashed,
                    created_at=now,
                )
            )
            await db.flush()
            if role is not None:
                db.add(
                    Membership(
                        principal_id=principal_id,
                        project_id=project_id,
                        role=role,
                        created_at=now,
                    )
                )

    asyncio.run(add_account())
    before = counts(sessions)
    with pytest.raises(seed.SeedError, match="not a project administrator"):
        seed.seed(url, "synthetic-limited", password)
    assert counts(sessions) == before
    # The refused sign-in is closed again.
    sessions_left = query(sessions, select(BrowserSession.revoked_at))
    assert all(row[0] is not None for row in sessions_left)


async def _first_project(sessions):
    async with sessions() as db:
        return (await db.execute(select(Project.id))).scalars().first()


def test_the_wire_payload_carries_no_key_or_prompt_text(stack, monkeypatch):
    _, url, _ = stack
    sent = []
    original = seed._request

    def spy(host, port, method, path, expected, **kwargs):
        if path == "/v1/ingest":
            sent.append(json.dumps(kwargs["payload"]))
        return original(host, port, method, path, expected, **kwargs)

    monkeypatch.setattr(seed, "_request", spy)
    seed.seed(url, USERNAME, PASSWORD)
    assert len(sent) == 12
    assert all("nxt_" not in body for body in sent)


def test_seeding_again_after_deleting_the_first_trace_says_why_it_fails(
    stack, monkeypatch, capsys
):
    _, url, sessions = stack
    assert run_main(monkeypatch, capsys, url)[0] == 0
    project = seed.PROJECTS[0].id

    async def delete_first_trace():
        async with sessions.begin() as db:
            await reconcile_trace(db, project, uuid.UUID(seed.layout()[0][0]))
        processed = 1
        while processed:
            async with sessions.begin() as db:
                processed = await sweep(db, project, "deletions", days=None, limit=100)

    asyncio.run(delete_first_trace())
    later = datetime.now(UTC) + timedelta(seconds=5)
    with pytest.raises(seed.SeedError, match="Seed an empty database"):
        seed.seed(url, USERNAME, PASSWORD, now=lambda: later)
