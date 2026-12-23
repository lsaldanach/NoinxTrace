"""A real PostgreSQL that stops, comes back, drops a connection or runs out of them.

The application connects through a local relay, so the tests can cut the database
off without stopping the server the other tests use.
"""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from app.api.v1 import judge, playground
from app.db.session import create_database_engine
from app.main import create_app
from tests.db.test_trust_boundaries_db import (
    callers,
    edits,
    judgement,
    query,
    world,
)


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
