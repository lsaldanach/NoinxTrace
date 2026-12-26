"""Replay through the mounted API, PostgreSQL runtime grants and a fake gateway."""

import asyncio
import json
import runpy
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app import provider_gateway
from app.api.v1 import playground
from app.core.sessions import csrf_token, session_digest
from app.db.admission import take_slot
from app.db.models import (
    BrowserSession,
    Job,
    Membership,
    Price,
    Principal,
    Project,
    ProjectJobBudget,
    ReplayResult,
    SpanSearchText,
)
from app.db.session import create_session_factory
from app.ingest.search_text import set_search_enabled
from app.ingest.storage import commit_batch
from app.ingest.validation import Batch
from app.main import create_app
from app.provider_gateway import (
    Completion,
    OpenAIGateway,
    RequestNotCharged,
    Route,
)
from app.read.cursors import utc_text

ORIGIN = "https://dashboard.test"
TOKEN = "A" * 43
SECOND_TOKEN = "B" * 43
HEADERS = {"Origin": ORIGIN, "X-CSRF-Token": csrf_token(TOKEN)}
ROOT = "/v1/replay"


class DummyGateway:
    def __init__(self):
        self.calls = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.completion = Completion("synthetic answer [masked]", 20, 4)

    def route(self, provider, model):
        if (provider, model) == ("openai", "fixture-model"):
            return Route(provider, model, "https://example.invalid/model")
        return None

    def contains_credential(self, text):
        return "private-provider-fixture" in text

    async def complete(self, route, prompt, max_output_tokens, *, deadline):
        self.calls.append((route, prompt, max_output_tokens))
        self.started.set()
        await self.release.wait()
        return self.completion


async def put_source(sessions, project, kind="model", capture="captured"):
    trace_id, span_id = str(uuid4()), str(uuid4())
    span = {
        "trace_id": trace_id,
        "span_id": span_id,
        "parent_span_id": None,
        "started_at": utc_text(datetime.now(UTC)),
        "name": "Synthetic operation",
        "kind": kind,
        "status": "success",
        "duration_ns": 1,
        "capture_policy_version": 1,
        "input": {"state": capture},
    }
    if capture == "captured":
        span["input"]["value"] = {
            "message": "original [masked] prompt",
            "api_key": "hidden fixture",
        }
    await commit_batch(sessions, project, Batch(str(uuid4()), [span]))
    return {
        "trace_id": trace_id,
        "span_id": span_id,
        "provider": "openai",
        "model": "fixture-model",
        "prompt": "edited [masked] prompt",
    }


def price(now, version="fixture-v1", input_rate=20):
    return Price(
        id=uuid4(),
        provider="openai",
        model="fixture-model",
        version=version,
        currency="USD",
        input_per_million=input_rate,
        output_per_million=25,
        effective_from=now,
    )


@asynccontextmanager
async def dashboard(url, settings, peppers, gateway=None):
    owner = create_async_engine(url, hide_parameters=True)
    sessions = create_session_factory(owner)
    actor, second, now = uuid4(), uuid4(), datetime.now(UTC)
    projects = {name: uuid4() for name in ("home", "other", "viewer", "foreign")}
    role = f"replay_runtime_{uuid4().hex}"
    grants = runpy.run_path(
        str(Path(__file__).resolve().parents[2] / "container-migrate.py")
    )["GRANTS"]
    async with owner.begin() as conn:
        await conn.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN")
        for grant in grants:
            await conn.exec_driver_sql(grant.replace("noinxtrace_runtime", role))
    runtime = create_async_engine(
        url, connect_args={"server_settings": {"role": role}}, hide_parameters=True
    )
    runtime_sessions = create_session_factory(runtime)
    try:
        async with sessions.begin() as db:
            db.add_all(
                Project(
                    id=project,
                    name="Synthetic",
                    search_text_enabled=True,
                    replay_enabled=True,
                )
                for project in projects.values()
            )
            db.add_all(
                Principal(
                    id=pid,
                    username=name,
                    password_hash="$argon2id$fixture",
                    created_at=now,
                )
                for pid, name in (
                    (actor, "fixture-operator"),
                    (second, "fixture-other"),
                )
            )
            await db.flush()
            db.add_all(
                Membership(
                    principal_id=actor,
                    project_id=project,
                    role="viewer" if name == "viewer" else "operator",
                    created_at=now,
                )
                for name, project in projects.items()
                if name != "foreign"
            )
            db.add(
                Membership(
                    principal_id=second,
                    project_id=projects["home"],
                    role="operator",
                    created_at=now,
                )
            )
            db.add_all(
                BrowserSession(
                    token_digest=session_digest(token),
                    principal_id=pid,
                    created_at=now,
                    last_seen_at=now,
                    expires_at=now + timedelta(days=1),
                )
                for token, pid in ((TOKEN, actor), (SECOND_TOKEN, second))
            )
            db.add_all(
                ProjectJobBudget(project_id=pid, currency="USD", limit_units=20)
                for pid in projects.values()
            )
            db.add(price(now - timedelta(days=1)))
        edits = await put_source(sessions, projects["home"])
        gateway = gateway or DummyGateway()
        app = create_app(
            settings=settings,
            peppers=peppers,
            session_factory=runtime_sessions,
            replay_gateway=gateway,
        )
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url=ORIGIN
        ) as client:
            client.cookies.set(settings.session_cookie_name, TOKEN)
            client.app = app
            yield client, sessions, runtime_sessions, projects, edits, gateway, actor
    finally:
        await runtime.dispose()
        async with owner.begin() as conn:
            await conn.exec_driver_sql(f"DROP OWNED BY {role}")
            await conn.exec_driver_sql(f"DROP ROLE {role}")
        await owner.dispose()


def scope(project):
    return {"project_id": str(project)}


async def preview(client, project, edits, headers=HEADERS):
    return await client.post(
        f"{ROOT}/preview", params=scope(project), headers=headers, json=edits
    )


async def ready(client, project, edits):
    response = await preview(client, project, edits)
    assert response.status_code == 200, response.text
    return response.json()


async def confirm(client, project, edits, grant, headers=HEADERS, key=None):
    return await client.post(
        ROOT,
        params=scope(project),
        headers=headers | {"Idempotency-Key": key or grant["idempotency_key"]},
        json=edits | {"preview_token": grant["preview_token"]},
    )


def test_concurrent_and_repeated_confirm_dispatch_once(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as ctx:
            client, owner, runtime, projects, edits, gateway, actor = ctx
            project = projects["home"]
            grant = await ready(client, project, edits)
            assert grant["diff"] == {
                "before": "original prompt",
                "after": "edited prompt",
            }
            assert grant["estimate"]["amount"] == "0.018180000000000000"
            assert grant["estimate"]["ceiling_minor_units"] == 2
            gateway.release.clear()
            first = asyncio.create_task(confirm(client, project, edits, grant))
            try:
                await asyncio.wait_for(gateway.started.wait(), 5)
                second = await asyncio.wait_for(
                    confirm(client, project, edits, grant), 5
                )
                assert second.status_code == 202, second.text
                assert second.json()["state"] == "dispatching"
                async with owner() as db:
                    assert (await db.get(ProjectJobBudget, project)).held_units == 2
            finally:
                gateway.release.set()
            winner = await first
            assert winner.status_code == 202, winner.text
            handle = winner.json()
            assert handle["result"] is None
            assert handle["replay_id"] == second.json()["replay_id"]
            read = await client.get(
                f"{ROOT}/{handle['replay_id']}", params=scope(project)
            )
            assert read.status_code == 200, read.text
            result = read.json()
            assert result | {"result": None} == handle
            assert result["actual_minor_units"] == 1
            assert result["state"] == "succeeded"
            assert result["result"]["actor_id"] == str(actor)
            assert result["result"]["source_trace_id"] == edits["trace_id"]
            assert result["source_span_id"] == edits["span_id"]
            assert len(result["result"]["preview_hash"]) == 64
            assert result["result"]["prompt"] == "edited prompt"
            assert result["result"]["output"] == "synthetic answer"
            assert (await confirm(client, project, edits, grant)).json() == handle
            assert len(gateway.calls) == 1
            assert gateway.calls[0][1:] == ("edited prompt", 512)

            async with runtime() as db:
                row = await db.get(ReplayResult, (project, UUID(result["replay_id"])))
                assert row.prompt == "edited prompt"
                for statement in (
                    "UPDATE replay_results SET output = 'fixture'",
                    "DELETE FROM replay_results",
                    "TRUNCATE replay_results",
                    "UPDATE projects SET replay_enabled = true",
                    "UPDATE jobs SET request_digest = request_digest",
                    "UPDATE project_job_budgets SET limit_units = limit_units",
                ):
                    with pytest.raises(DBAPIError) as denied:
                        async with db.begin_nested():
                            await db.execute(sa.text(statement))
                    assert denied.value.orig.sqlstate == "42501"
            await set_search_enabled(owner, project, False)
            async with owner() as db:
                assert (
                    await db.get(ReplayResult, (project, UUID(result["replay_id"])))
                    is None
                )
                assert (
                    await db.get(Job, (project, UUID(result["replay_id"])))
                ).state == "succeeded"
            assert (
                await client.get(f"{ROOT}/{result['replay_id']}", params=scope(project))
            ).status_code == 404

    asyncio.run(exercise())


@pytest.mark.parametrize("revocation", ["role", "project", "search", "session"])
def test_revoked_between_preview_and_dispatch(
    migrated_database, auth_settings, peppers, revocation
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as ctx:
            client, owner, _, projects, edits, gateway, actor = ctx
            project = projects["home"]
            grant = await ready(client, project, edits)
            if revocation == "search":
                await set_search_enabled(owner, project, False)
            else:
                async with owner.begin() as db:
                    if revocation == "role":
                        await db.execute(
                            sa.delete(Membership).where(
                                Membership.project_id == project,
                                Membership.principal_id == actor,
                            )
                        )
                    elif revocation == "project":
                        await db.execute(
                            sa.update(Project)
                            .where(Project.id == project)
                            .values(replay_enabled=False)
                        )
                    else:
                        await db.execute(
                            sa.update(BrowserSession)
                            .where(BrowserSession.principal_id == actor)
                            .values(revoked_at=datetime.now(UTC))
                        )
            assert (await confirm(client, project, edits, grant)).status_code == (
                401 if revocation == "session" else 404
            )
            assert gateway.calls == []
            async with owner() as db:
                assert await db.scalar(sa.select(sa.func.count()).select_from(Job)) == 0

    asyncio.run(exercise())


@pytest.mark.parametrize("revocation", ["role", "project", "session"])
def test_access_revoked_during_the_gateway_call_still_returns_a_handle(
    migrated_database, auth_settings, peppers, revocation
):
    """The provider call happened, so the answer is a content-free handle, never a 404."""

    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as ctx:
            client, owner, _, projects, edits, gateway, actor = ctx
            project = projects["home"]
            grant = await ready(client, project, edits)
            gateway.release.clear()
            sending = asyncio.create_task(confirm(client, project, edits, grant))
            try:
                await asyncio.wait_for(gateway.started.wait(), 5)
                async with owner.begin() as db:
                    if revocation == "role":
                        await db.execute(
                            sa.delete(Membership).where(
                                Membership.project_id == project,
                                Membership.principal_id == actor,
                            )
                        )
                    elif revocation == "project":
                        await db.execute(
                            sa.update(Project)
                            .where(Project.id == project)
                            .values(replay_enabled=False)
                        )
                    else:
                        await db.execute(
                            sa.update(BrowserSession)
                            .where(BrowserSession.principal_id == actor)
                            .values(revoked_at=datetime.now(UTC))
                        )
            finally:
                gateway.release.set()
            response = await sending
            assert response.status_code == 202, response.text
            handle = response.json()
            assert handle["result"] is None
            assert handle["state"] in {"succeeded", "uncertain"}
            assert set(handle) == {
                "replay_id",
                "source_span_id",
                "state",
                "currency",
                "ceiling_minor_units",
                "actual_minor_units",
                "result",
            }
            for text in ("synthetic answer", "edited", "original", "prompt"):
                assert text not in response.text
            assert len(gateway.calls) == 1
            # Content is only available through the full policy.
            read = await client.get(
                f"{ROOT}/{handle['replay_id']}", params=scope(project)
            )
            assert read.status_code == (401 if revocation == "session" else 404)
            assert "synthetic answer" not in read.text
            async with owner() as db:
                job = await db.get(Job, (project, UUID(handle["replay_id"])))
                assert job is not None and job.state == handle["state"]

    asyncio.run(exercise())


def test_changed_preview_actor_scope_price_or_key_is_rejected(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        settings = auth_settings()
        async with dashboard(migrated_database, settings, peppers) as ctx:
            client, owner, _, projects, edits, gateway, _ = ctx
            project = projects["home"]
            grant = await ready(client, project, edits)
            assert (
                await confirm(client, project, edits | {"prompt": "changed"}, grant)
            ).status_code == 409
            assert (
                await confirm(client, project, edits, grant, key=uuid4().hex)
            ).status_code == 409
            assert (
                await confirm(client, projects["other"], edits, grant)
            ).status_code == 409
            client.cookies.set(settings.session_cookie_name, SECOND_TOKEN)
            second_headers = {
                "Origin": ORIGIN,
                "X-CSRF-Token": csrf_token(SECOND_TOKEN),
            }
            assert (
                await confirm(client, project, edits, grant, headers=second_headers)
            ).status_code == 409
            client.cookies.set(settings.session_cookie_name, TOKEN)
            async with owner.begin() as db:
                db.add(price(datetime.now(UTC), version="fixture-v2", input_rate=10))
            assert (await confirm(client, project, edits, grant)).status_code == 409
            assert gateway.calls == []

    asyncio.run(exercise())


@pytest.mark.parametrize("revocation", ["project", "session", "source"])
def test_final_marker_rechecks_after_loading_preview(
    migrated_database, auth_settings, peppers, monkeypatch, revocation
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as ctx:
            client, owner, _, projects, edits, gateway, actor = ctx
            project = projects["home"]
            grant = await ready(client, project, edits)
            original = playground._plan

            async def revoke_after_plan(*args):
                plan = await original(*args)
                async with owner.begin() as db:
                    if revocation == "project":
                        await db.execute(
                            sa.update(Project)
                            .where(Project.id == project)
                            .values(replay_enabled=False)
                        )
                    elif revocation == "session":
                        await db.execute(
                            sa.update(BrowserSession)
                            .where(BrowserSession.principal_id == actor)
                            .values(revoked_at=datetime.now(UTC))
                        )
                    else:
                        await db.execute(
                            sa.delete(SpanSearchText).where(
                                SpanSearchText.project_id == project,
                                SpanSearchText.span_id == UUID(edits["span_id"]),
                            )
                        )
                return plan

            monkeypatch.setattr(playground, "_plan", revoke_after_plan)
            assert (await confirm(client, project, edits, grant)).status_code == 404
            assert gateway.calls == []
            async with owner() as db:
                assert (await db.get(ProjectJobBudget, project)).held_units == 0
                assert await db.scalar(sa.select(sa.func.count()).select_from(Job)) == 0

    asyncio.run(exercise())


def test_late_commit_acknowledgement_does_not_send(
    migrated_database, auth_settings, peppers, monkeypatch
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as ctx:
            client, _, _, projects, edits, gateway, _ = ctx
            project = projects["home"]
            grant = await ready(client, project, edits)
            original = playground.JobService.dispatch_once

            async def late_ack(*args, **kwargs):
                result = await original(*args, **kwargs)
                await asyncio.sleep(1.1)
                return result

            monkeypatch.setattr(playground, "LEASE_SECONDS", 1)
            monkeypatch.setattr(playground.JobService, "dispatch_once", late_ack)
            response = await confirm(client, project, edits, grant)
            assert response.status_code == 202, response.text
            assert response.json()["state"] == "uncertain"
            assert gateway.calls == []

    asyncio.run(exercise())


def test_timeout_holds_budget_and_retry_does_not_dispatch(
    migrated_database, auth_settings, peppers, monkeypatch
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as ctx:
            client, owner, _, projects, edits, gateway, _ = ctx
            project = projects["home"]
            grant = await ready(client, project, edits)
            gateway.release.clear()
            monkeypatch.setattr(playground, "TIMEOUT_SECONDS", 0.03)
            response = await confirm(client, project, edits, grant)
            assert response.status_code == 202
            payload = response.json()
            assert payload["state"] == "uncertain"
            assert payload["result"] is None
            assert (await confirm(client, project, edits, grant)).json() == payload
            assert len(gateway.calls) == 1
            async with owner() as db:
                budget = await db.get(ProjectJobBudget, project)
                assert budget.held_units == grant["estimate"]["ceiling_minor_units"]
                assert budget.spent_units == 0
                assert (
                    await db.scalar(
                        sa.select(sa.func.count()).select_from(ReplayResult)
                    )
                    == 0
                )

    asyncio.run(exercise())


@pytest.mark.parametrize("settlement", ["recorded", "refused", "broken"])
def test_uncharged_call_releases_the_reservation_when_it_can_be_recorded(
    migrated_database, auth_settings, peppers, monkeypatch, settlement
):
    class Refusing(DummyGateway):
        async def complete(self, *args, **kwargs):
            await super().complete(*args, **kwargs)
            raise RequestNotCharged("provider refused the request")

    async def complete(*args, **kwargs):
        if settlement == "broken":
            raise RuntimeError("settlement unavailable")
        return False

    async def exercise():
        gateway = Refusing()
        async with dashboard(
            migrated_database, auth_settings(), peppers, gateway
        ) as ctx:
            client, owner, _, projects, edits, _, _ = ctx
            project = projects["home"]
            grant = await ready(client, project, edits)
            if settlement != "recorded":
                monkeypatch.setattr(playground.JobService, "complete", complete)
            response = await confirm(client, project, edits, grant)
            assert response.status_code == 202, response.text
            payload = response.json()
            released = settlement == "recorded"
            assert payload["state"] == ("failed" if released else "uncertain")
            assert payload["actual_minor_units"] == (0 if released else None)
            assert payload["result"] is None
            assert "refused the request" not in response.text
            assert (await confirm(client, project, edits, grant)).json() == payload
            assert len(gateway.calls) == 1
            ceiling = grant["estimate"]["ceiling_minor_units"]
            async with owner() as db:
                budget = await db.get(ProjectJobBudget, project)
                assert budget.held_units == (0 if released else ceiling)
                assert budget.spent_units == 0

    asyncio.run(exercise())


def test_scope_origin_csrf_eligibility_route_and_input_bounds(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as ctx:
            client, owner, _, projects, edits, gateway, _ = ctx
            home = projects["home"]
            grant = await ready(client, home, edits)
            for project in (projects["viewer"], projects["foreign"]):
                assert (await preview(client, project, edits)).status_code == 404
                assert (await confirm(client, project, edits, grant)).status_code == 404
            assert (await preview(client, projects["other"], edits)).status_code == 404
            for headers in (
                {"Origin": ORIGIN},
                HEADERS | {"Origin": "https://other.test"},
            ):
                assert (await preview(client, home, edits, headers)).status_code == 403
                assert (
                    await confirm(client, home, edits, grant, headers)
                ).status_code == 403
            for extra in (
                {"url": "https://example.invalid"},
                {"base_url": "https://example.invalid"},
                {"headers": {"X-Fixture": "value"}},
                {"tools": []},
            ):
                assert (await preview(client, home, edits | extra)).status_code == 400
                assert (
                    await confirm(client, home, edits | extra, grant)
                ).status_code == 400
            assert (
                await preview(client, home, edits | {"model": "unknown"})
            ).status_code == 404
            for prompt in (
                "a" * 4097,
                "🟢" * 1025,
                "private-provider-fixture",
                "a" * 28_000,
            ):
                expected = 413 if len(prompt) == 28_000 else 400
                assert (
                    await preview(client, home, edits | {"prompt": prompt})
                ).status_code == expected
            for source in (
                await put_source(owner, home, kind="agent"),
                await put_source(owner, home, capture="masked"),
            ):
                assert (await preview(client, home, source)).status_code == 404
            async with owner.begin() as db:
                await db.execute(
                    sa.update(ProjectJobBudget)
                    .where(ProjectJobBudget.project_id == home)
                    .values(limit_units=0)
                )
            assert (await confirm(client, home, edits, grant)).status_code == 409
            assert gateway.calls == []

    asyncio.run(exercise())


def raw_body(edits, **extra):
    # Escape sequences reach the server as text, so a lone surrogate arrives as
    # the six characters \\ud800 exactly as an attacker would send them.
    body = json.dumps(edits | extra | {"prompt": "MARK"}).replace("MARK", "a\\ud800b")
    return {"content": body, "headers": HEADERS | {"Content-Type": "application/json"}}


def test_lone_surrogate_prompt_is_a_client_error(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as ctx:
            client, owner, _, projects, edits, gateway, _ = ctx
            home = projects["home"]
            grant = await ready(client, home, edits)
            sent = raw_body(edits)
            response = await client.post(
                f"{ROOT}/preview",
                params=scope(home),
                content=sent["content"],
                headers=sent["headers"],
            )
            assert response.status_code == 400
            sent = raw_body(edits, preview_token=grant["preview_token"])
            response = await client.post(
                ROOT,
                params=scope(home),
                content=sent["content"],
                headers=sent["headers"] | {"Idempotency-Key": grant["idempotency_key"]},
            )
            assert response.status_code == 400
            assert gateway.calls == []
            async with owner() as db:
                assert await db.scalar(sa.select(sa.func.count()).select_from(Job)) == 0

    asyncio.run(exercise())


def test_surrogate_in_provider_reply_is_uncertain_without_result(
    migrated_database, auth_settings, peppers, monkeypatch
):
    reply = json.dumps(
        {
            "choices": [
                {
                    "message": {"role": "assistant", "content": "MARK"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 4},
        }
    ).replace("MARK", "a\\ud800b")

    async def exercise():
        gateway = OpenAIGateway(frozenset({"fixture-model"}), "LocalFixtureA0" * 2)
        sent = []

        class Wire:
            transport = None

            def __init__(self):
                self.transport = self

            def write(self, data):
                sent.append(data)

            async def drain(self):
                pass

            def abort(self):
                pass

        async def connect():
            reader = asyncio.StreamReader()
            body = reply.encode()
            reader.feed_data(
                b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body
            )
            return reader, Wire()

        monkeypatch.setattr(provider_gateway, "_connect", connect)
        async with dashboard(
            migrated_database, auth_settings(), peppers, gateway
        ) as ctx:
            client, owner, _, projects, edits, _, _ = ctx
            project = projects["home"]
            grant = await ready(client, project, edits)
            response = await confirm(client, project, edits, grant)
            assert response.status_code == 202, response.text
            assert response.json()["state"] == "uncertain"
            assert response.json()["result"] is None
            assert len(sent) == 1
            async with owner() as db:
                budget = await db.get(ProjectJobBudget, project)
                assert budget.held_units == grant["estimate"]["ceiling_minor_units"]
                assert (
                    await db.scalar(
                        sa.select(sa.func.count()).select_from(ReplayResult)
                    )
                    == 0
                )

    asyncio.run(exercise())


def test_unexpected_error_after_gateway_is_uncertain_and_generic(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as ctx:
            client, owner, _, projects, edits, gateway, _ = ctx
            project = projects["home"]
            grant = await ready(client, project, edits)
            # A malformed double returns a usage value the service cannot compare.
            gateway.completion = Completion("synthetic", "twenty", 4)
            response = await confirm(client, project, edits, grant)
            assert response.status_code == 503
            assert "twenty" not in response.text
            assert len(gateway.calls) == 1
            async with owner() as db:
                job = (await db.execute(sa.select(Job))).scalar_one()
                assert job.state == "uncertain"
                assert (await db.get(ProjectJobBudget, project)).held_units == grant[
                    "estimate"
                ]["ceiling_minor_units"]
                assert (
                    await db.scalar(
                        sa.select(sa.func.count()).select_from(ReplayResult)
                    )
                    == 0
                )
            retry = await confirm(client, project, edits, grant)
            assert retry.json()["state"] == "uncertain"
            assert len(gateway.calls) == 1

    asyncio.run(exercise())


def test_one_operator_cannot_take_every_replay_slot(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        settings = auth_settings()
        async with dashboard(migrated_database, settings, peppers) as ctx:
            client, _, _, projects, edits, gateway, _ = ctx
            project = projects["home"]
            grants = []
            for number in range(3):
                variant = edits | {"prompt": f"edited prompt {number}"}
                grants.append((variant, await ready(client, project, variant)))
            gateway.release.clear()
            held = [
                asyncio.create_task(confirm(client, project, *pair))
                for pair in grants[:2]
            ]
            try:
                for _ in range(100):
                    if len(gateway.calls) == 2:
                        break
                    await asyncio.sleep(0.05)
                assert len(gateway.calls) == 2
                third = await confirm(client, project, *grants[2])
                assert third.status_code == 429
                assert third.headers["Retry-After"] == "1"
                assert len(gateway.calls) == 2
                # The shared pool still has room for another operator.
                second = {"Origin": ORIGIN, "X-CSRF-Token": csrf_token(SECOND_TOKEN)}
                variant = edits | {"prompt": "edited prompt other"}
                async with AsyncClient(
                    transport=ASGITransport(app=client.app), base_url=ORIGIN
                ) as peer:
                    peer.cookies.set(settings.session_cookie_name, SECOND_TOKEN)
                    other = await preview(peer, project, variant, second)
                    assert other.status_code == 200, other.text
                    held.append(
                        asyncio.create_task(
                            confirm(peer, project, variant, other.json(), second)
                        )
                    )
                    for _ in range(100):
                        if len(gateway.calls) == 3:
                            break
                        await asyncio.sleep(0.05)
                    assert len(gateway.calls) == 3
                    gateway.release.set()
                    assert [(await task).status_code for task in held] == [202] * 3
            finally:
                gateway.release.set()
            # Slots return when work ends.
            assert (await confirm(client, project, *grants[2])).status_code == 202

    asyncio.run(exercise())


def test_preview_is_limited_per_operator_and_project(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as ctx:
            client, owner, _, projects, edits, _, actor = ctx
            home = projects["home"]
            scope = f"replay-preview:{home}:{actor}"
            async with owner.begin() as first, owner.begin() as second:
                await take_slot(first, scope, 2)
                await take_slot(second, scope, 2)
                busy = await preview(client, home, edits)
                assert busy.status_code == 429
                assert busy.headers["Retry-After"] == "1"
                assert (
                    await preview(client, projects["other"], edits)
                ).status_code == 404
            assert (await preview(client, home, edits)).status_code == 200

    asyncio.run(exercise())
