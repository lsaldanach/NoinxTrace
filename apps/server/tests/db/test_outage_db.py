"""A real PostgreSQL that stops, comes back, drops a connection or runs out of them.

The application connects through a local relay, so the tests can cut the database
off without stopping the server the other tests use.
"""

import asyncio
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from app.api.v1 import judge, playground, traces
from app.db.errors import is_database_unavailable
from app.db.session import create_database_engine
from app.ingest import storage
from app.main import create_app
from tests.db.test_trust_boundaries_db import (
    CASES,
    INGEST,
    KEY_PATH,
    callers,
    edits,
    envelope,
    judgement,
    query,
    span,
    url,
    world,
)

PROBES = {"/healthz", "/readyz"}
REQUESTER = ("/v1/replay", "/v1/replay/preview", "/v1/replay/{replay_id}")


class Relay:
    """Forward loopback connections, or drop them all while the database is down."""

    def __init__(self, host, port):
        self.upstream = (host, port)
        self.down = False
        self.open = set()

    async def start(self):
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    def cut(self):
        self.down = True
        for writer in list(self.open):
            writer.transport.abort()

    def restore(self):
        self.down = False

    async def close(self):
        self.cut()
        self.server.close()
        await self.server.wait_closed()

    async def _serve(self, reader, writer):
        if self.down:
            writer.transport.abort()
            return
        upstream_reader, upstream_writer = await asyncio.open_connection(*self.upstream)
        pair = (writer, upstream_writer)
        self.open.update(pair)

        async def pipe(source, target):
            try:
                while data := await source.read(65536):
                    target.write(data)
                    await target.drain()
            except OSError:
                pass
            finally:
                target.close()

        try:
            await asyncio.gather(
                pipe(reader, upstream_writer), pipe(upstream_reader, writer)
            )
        finally:
            self.open.difference_update(pair)


@asynccontextmanager
async def relayed(env, database, peppers, monkeypatch, **engine_options):
    """A second application, built as production builds it, behind the relay."""
    relay = Relay(database.host, database.port)
    await relay.start()
    through = database.set(host="127.0.0.1", port=relay.port)
    monkeypatch.setenv(
        "NOINXTRACE_DATABASE_URL", through.render_as_string(hide_password=False)
    )
    engine = create_database_engine(**engine_options) if engine_options else None
    app = create_app(
        settings=env.settings,
        peppers=peppers,
        engine=engine,
        evaluation_autostart=False,
    )
    app.state.replay_gateway = env.provider
    try:
        yield SimpleNamespace(
            app=app, settings=env.settings, home=env.home, relay=relay
        )
    finally:
        await app.state.context.session_factory.kw["bind"].dispose()
        await app.state.admission_sessions.kw["bind"].dispose()
        await relay.close()


def assert_outage(response, *, retry="5"):
    assert response.status_code == 503, response.text
    assert response.json()["code"] == "temporarily_unavailable"
    assert response.headers.get("retry-after") == retry
    assert "set-cookie" not in response.headers


async def recovered(send):
    for _ in range(3):
        response = await send()
        if response.status_code != 503:
            return response
    raise AssertionError("the application did not recover")


def test_requests_are_refused_while_the_database_is_down_and_work_again_after(
    migrated_database, auth_settings, peppers, monkeypatch, caplog
):
    """The database is gone before each request, so these fail at authentication.

    The tests below cut it off after the caller is authenticated.
    """
    caplog.set_level(logging.INFO, logger="noinxtrace")

    async def exercise():
        async with (
            world(migrated_database, auth_settings(otlp_enabled=True), peppers) as env,
            relayed(env, migrated_database, peppers, monkeypatch) as cut,
            callers(cut) as who,
        ):
            reads = ("/v1/session", "/v1/traces", "/v1/metrics")

            async def read_all():
                for path in reads:
                    response = await who["admin"].get(path, **query(cut.home))
                    assert response.status_code == 200, (path, response.text)

            await read_all()
            cut.relay.cut()
            caplog.clear()
            for method, path, expected, build in CASES:
                if path in PROBES:
                    continue
                name = "operator" if path in REQUESTER else "admin"
                name = "ingest" if expected == INGEST else name
                response = await who[name].request(
                    method, url(path, cut.home), **build(cut.home)
                )
                assert_outage(response)
            for secret in ("127.0.0.1", "SELECT", "synthetic-wrong", "Traceback"):
                assert secret not in caplog.text

            cut.relay.restore()
            # Each pool may still hold one dead connection, which fails once and
            # makes the pool discard the rest.
            await recovered(lambda: who["admin"].get("/v1/session"))
            # The outage neither ended the session nor deleted anything.
            await read_all()

    asyncio.run(exercise())


def test_a_connection_that_dies_and_an_exhausted_pool_are_outages(
    migrated_database, auth_settings, peppers, monkeypatch
):
    async def exercise():
        options = {"pool_size": 1, "max_overflow": 0, "pool_timeout": 0.2}
        async with (
            world(migrated_database, auth_settings(), peppers) as env,
            relayed(
                env,
                migrated_database,
                peppers,
                monkeypatch,
                pool_options=options,
            ) as cut,
            callers(cut) as who,
        ):

            async def read():
                return await who["admin"].get("/v1/traces", **query(cut.home))

            assert (await read()).status_code == 200

            async def terminated(db, *args, **kwargs):
                await db.execute(
                    sa.text("SELECT pg_terminate_backend(pg_backend_pid())")
                )

            with monkeypatch.context() as patched:
                patched.setattr(traces.repository, "list_traces", terminated)
                assert_outage(await read())
            assert (await read()).status_code == 200

            # The server closes an idle pooled connection behind the application.
            async with env.owner.begin() as owner:
                await owner.execute(
                    sa.text(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname = current_database() "
                        "AND application_name = 'noinxtrace-api'"
                    )
                )
            await asyncio.sleep(0.2)
            assert_outage(await read())
            assert (await read()).status_code == 200

            engine = cut.app.state.context.session_factory.kw["bind"]
            async with engine.connect():
                assert_outage(await read())
            assert (await read()).status_code == 200

    asyncio.run(exercise())


def cut_at_next_commit(cut, monkeypatch, owner, name):
    """Cut the database at the first commit after ``owner.name`` has run."""
    engine = cut.app.state.context.session_factory.kw["bind"].sync_engine
    original = getattr(owner, name)
    armed = []

    async def run_then_arm(*args, **kwargs):
        result = await original(*args, **kwargs)
        armed.append(True)
        return result

    def commit(connection):
        if armed:
            armed.clear()
            cut.relay.cut()

    monkeypatch.setattr(owner, name, run_then_arm)
    sa.event.listen(engine, "commit", commit)


async def count_of(env, statement, **values):
    async with env.owner() as db:
        return await db.scalar(sa.text(statement), values)


def test_an_ingest_commit_that_fails_writes_nothing_and_can_be_repeated(
    migrated_database, auth_settings, peppers, monkeypatch
):
    async def exercise():
        async with (
            world(migrated_database, auth_settings(), peppers) as env,
            relayed(env, migrated_database, peppers, monkeypatch) as cut,
            callers(cut) as who,
        ):
            sent = span()
            batch = envelope(sent)
            spans = "SELECT count(*) FROM spans WHERE span_id = :id"
            traces_ = "SELECT count(*) FROM traces WHERE trace_id = :id"

            async def send():
                return await who["ingest"].post("/v1/ingest", json=batch)

            with monkeypatch.context() as patched:
                cut_at_next_commit(cut, patched, storage, "_update_traces")
                assert_outage(await send())
            assert cut.relay.down
            assert await count_of(env, spans, id=sent["span_id"]) == 0
            assert await count_of(env, traces_, id=sent["trace_id"]) == 0

            cut.relay.restore()
            first = await recovered(send)
            assert first.status_code == 200, first.text
            assert (first.json()["accepted"], first.json()["duplicates"]) == (1, 0)
            second = await send()
            assert (second.json()["accepted"], second.json()["duplicates"]) == (0, 1)
            assert await count_of(env, spans, id=sent["span_id"]) == 1
            counted = "SELECT span_count FROM traces WHERE trace_id = :id"
            assert await count_of(env, counted, id=sent["trace_id"]) == 1

    asyncio.run(exercise())


def test_losing_the_database_after_authentication_fails_reads_and_writes(
    migrated_database, auth_settings, peppers, monkeypatch
):
    async def exercise():
        async with (
            world(migrated_database, auth_settings(), peppers) as env,
            relayed(env, migrated_database, peppers, monkeypatch) as cut,
            callers(cut) as who,
        ):
            admin = who["admin"]
            assert (await admin.get("/v1/session")).status_code == 200
            original = traces.repository.list_traces

            async def cut_then_list(*args, **kwargs):
                cut.relay.cut()
                return await original(*args, **kwargs)

            async def read():
                return await admin.get("/v1/traces", **query(cut.home))

            with monkeypatch.context() as patched:
                patched.setattr(traces.repository, "list_traces", cut_then_list)
                assert_outage(await read())
            assert cut.relay.down
            cut.relay.restore()
            assert (await recovered(read)).status_code == 200

            # A repeat of a revocation changes nothing, so it may be invited.
            path = url(KEY_PATH + "/{public_id}/revoke", cut.home)
            public_id = cut.home["public_id"]
            revoked = (
                "SELECT count(*) FROM ingest_keys "
                "WHERE public_id = :id AND revoked_at IS NOT NULL"
            )

            async def revoke():
                return await admin.post(path)

            with monkeypatch.context() as patched:
                cut_at_next_commit(
                    cut, patched, cut.app.state.context.ingest_keys, "revoke"
                )
                assert_outage(await revoke())
            assert cut.relay.down
            assert await count_of(env, revoked, id=public_id) == 0
            cut.relay.restore()
            assert (await recovered(revoke)).status_code == 200
            assert await count_of(env, revoked, id=public_id) == 1

    asyncio.run(exercise())


@pytest.mark.parametrize("operation", ["create", "rotate"])
def test_losing_the_database_while_issuing_a_key_does_not_invite_a_repeat(
    migrated_database, auth_settings, peppers, monkeypatch, operation
):
    async def exercise():
        async with (
            world(migrated_database, auth_settings(), peppers) as env,
            relayed(env, migrated_database, peppers, monkeypatch) as cut,
            callers(cut) as who,
        ):
            path = url(KEY_PATH, cut.home)
            if operation == "rotate":
                path += f"/{cut.home['public_id']}/rotate"
            keys = "SELECT count(*) FROM ingest_keys"
            before = await count_of(env, keys)
            cut_at_next_commit(
                cut, monkeypatch, cut.app.state.context.ingest_keys, operation
            )
            assert_outage(await who["admin"].post(path), retry=None)
            assert cut.relay.down
            assert await count_of(env, keys) == before

    asyncio.run(exercise())


@pytest.mark.parametrize("operation", ["replay", "judge"])
@pytest.mark.parametrize("lost", ["before the settlement", "before the answer"])
def test_losing_the_database_after_a_paid_send_does_not_invite_a_repeat(
    migrated_database, auth_settings, peppers, monkeypatch, operation, lost
):
    async def exercise():
        async with (
            world(migrated_database, auth_settings(), peppers) as env,
            relayed(env, migrated_database, peppers, monkeypatch) as cut,
            callers(cut) as who,
        ):
            x, operator = cut.home, who["operator"]
            if operation == "replay":
                preview = await operator.post(
                    "/v1/replay/preview", **query(x), json=edits(x)
                )
                token = preview.json()["preview_token"]
                path = "/v1/replay"
                request = query(x) | {
                    "json": edits(x) | {"preview_token": token},
                    "headers": {"Idempotency-Key": preview.json()["idempotency_key"]},
                }
            else:
                path = f"/v1/eval-runs/{x['run_id']}/judgements"
                request = judgement(x)
            complete, sent, repeating = env.provider.complete, [], []

            async def send_then_lose_the_database(*args, **kwargs):
                sent.append(None)
                completion = await complete(*args, **kwargs)
                if lost == "before the settlement":
                    cut.relay.cut()
                return completion

            monkeypatch.setattr(env.provider, "complete", send_then_lose_the_database)
            if lost == "before the answer":
                # The settlement commits; the read of the handle then fails.
                module, name = (
                    (playground, "_status")
                    if operation == "replay"
                    else (judge, "_handle")
                )
                answer = getattr(module, name)

                async def lose_then_answer(*args, **kwargs):
                    if sent and not cut.relay.down and not repeating:
                        cut.relay.cut()
                    return await answer(*args, **kwargs)

                monkeypatch.setattr(module, name, lose_then_answer)
            assert_outage(await operator.post(path, **request), retry=None)
            cut.relay.restore()
            repeating.append(None)
            repeated = await recovered(lambda: operator.post(path, **request))
            assert repeated.status_code == 202, repeated.text
            assert len(sent) == 1

    asyncio.run(exercise())


async def raised_by(engine, statement, *, before=(), **values):
    try:
        async with engine.connect() as connection:
            for prior in before:
                await connection.execute(sa.text(prior))
            await connection.execute(statement, values)
    except Exception as error:  # noqa: BLE001 - the caller classifies it
        return error
    raise AssertionError("the statement did not fail")


@pytest.mark.parametrize(
    ("statement", "before", "values", "unavailable"),
    [
        ("select pg_sleep(1)", ("set local statement_timeout = 50",), {}, True),
        ("create table refused (a int)", ("set transaction read only",), {}, True),
        ("select cast(:v as int)", (), {"v": "x"}, False),
        ("select cast(:v as int)", (), {"v": 2**40}, False),
        ("select cast(:v as text)", (), {"v": "a\x00"}, False),
        ("select cast(:v as text)", (), {"v": "\ud800"}, False),
        ("select " + ",".join(["1"] * 2000), (), {}, False),
        ("select lastval()", (), {}, False),
        ("select * from missing", (), {}, False),
        (
            "select 1 where 1 in (" + ",".join(f":p{n}" for n in range(40000)) + ")",
            (),
            {f"p{n}": 1 for n in range(40000)},
            False,
        ),
    ],
    ids=[
        "statement timeout",
        "read-only server",
        "unencodable type",
        "integer overflow",
        "nul byte",
        "lone surrogate",
        "program limit",
        "object not in state",
        "missing table",
        "too many arguments",
    ],
)
def test_the_driver_errors_are_told_apart(
    migrated_database, statement, before, values, unavailable
):
    async def scenario():
        engine = create_database_engine()
        try:
            error = await raised_by(engine, sa.text(statement), before=before, **values)
        finally:
            await engine.dispose()
        assert is_database_unavailable(error) is unavailable, type(error).__name__

    asyncio.run(scenario())


@pytest.mark.parametrize("refusal", ["no such role", "connections closed", "limit"])
def test_a_database_that_refuses_the_application_is_an_outage(
    migrated_database, monkeypatch, refusal
):
    database = migrated_database.database
    role = f"limited_{database}"[:63]

    async def scenario():
        admin = create_async_engine(
            migrated_database.set(database="postgres"), isolation_level="AUTOCOMMIT"
        )
        async with admin.connect() as owner:
            target = migrated_database
            if refusal == "connections closed":
                await owner.execute(
                    sa.text(f'alter database "{database}" allow_connections false')
                )
            else:
                target = target.set(username=role)
            if refusal == "limit":
                await owner.execute(
                    sa.text(f'create role "{role}" login connection limit 0')
                )
            monkeypatch.setenv(
                "NOINXTRACE_DATABASE_URL",
                target.render_as_string(hide_password=False),
            )
            engine = create_database_engine()
            try:
                error = await raised_by(engine, sa.text("select 1"))
                assert is_database_unavailable(error), type(error).__name__
            finally:
                await engine.dispose()
                if refusal == "limit":
                    await owner.execute(sa.text(f'drop role "{role}"'))
                if refusal == "connections closed":
                    await owner.execute(
                        sa.text(f'alter database "{database}" allow_connections true')
                    )
        await admin.dispose()

    asyncio.run(scenario())


def test_a_statement_made_stale_by_a_schema_change_is_retryable(migrated_database):
    async def scenario():
        engine = create_database_engine(
            pool_options={"pool_size": 1, "max_overflow": 0}
        )
        other = create_database_engine()
        statement = sa.text("select * from stale")
        try:
            async with other.begin() as connection:
                await connection.execute(sa.text("create table stale (a int)"))
            async with engine.connect() as connection:
                await connection.execute(statement)
            async with other.begin() as connection:
                await connection.execute(sa.text("alter table stale add b int"))
            assert is_database_unavailable(await raised_by(engine, statement))
            async with engine.connect() as connection:
                await connection.execute(statement)
        finally:
            await engine.dispose()
            await other.dispose()

    asyncio.run(scenario())
