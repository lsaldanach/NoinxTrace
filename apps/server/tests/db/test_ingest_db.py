"""Exercise v1 ingestion against a disposable PostgreSQL 16 database."""

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from httpx2 import ASGITransport, AsyncClient, ReadError
from sqlalchemy.ext.asyncio import create_async_engine

from app.api.v1 import ingest
from app.core.ingest_keys import IngestKeyService
from app.db.models import Project, Span, Trace
from app.db.session import create_session_factory
from app.main import create_app

FIXTURES = (
    Path(__file__).resolve().parents[4] / "docs" / "contracts" / "v1" / "fixtures"
)
PATH = "/v1/ingest"
ORIGIN = "https://dashboard.test"


def sample(name="valid-nested.json"):
    return (FIXTURES / name).read_bytes()


@asynccontextmanager
async def endpoint(url, settings, peppers, projects):
    engine = create_async_engine(url, hide_parameters=True)
    sessions = create_session_factory(engine)
    try:
        headers = []
        async with sessions.begin() as db:
            for project in projects:
                db.add(Project(id=project, name="Synthetic project"))
            await db.flush()
            for project in projects:
                issued = await IngestKeyService(peppers).create(db, project)
                headers.append(
                    {
                        "Authorization": f"Bearer {issued.key}",
                        "Content-Type": "application/json",
                    }
                )
        app = create_app(settings=settings, peppers=peppers, session_factory=sessions)
        yield app, sessions, headers
    finally:
        await engine.dispose()


def test_pg_published_cases_and_project_isolation(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        project_a, project_b = uuid4(), uuid4()
        async with (
            endpoint(
                migrated_database, auth_settings(), peppers, [project_a, project_b]
            ) as (app, sessions, (a_headers, b_headers)),
            AsyncClient(transport=ASGITransport(app=app), base_url=ORIGIN) as client,
        ):
            cases = json.loads(sample("cases.json"))
            for case in cases["cases"]:
                response = await client.post(
                    PATH, content=sample(case["request"]), headers=a_headers
                )
                assert response.status_code == case["expected"]["status"], case["name"]
                actual = response.json()
                if "request_id" in actual:
                    assert actual["request_id"] == response.headers["x-request-id"]
                    actual["request_id"] = cases["request_id"]
                assert actual == case["expected"]["body"], case["name"]
                async with sessions() as db:
                    assert (
                        await db.scalar(sa.select(sa.func.count()).select_from(Span))
                        == case["stored"]
                    )

            other = json.loads(sample())
            other["spans"][0]["name"] = "Different label with the same span ID"
            separate = await client.post(PATH, json=other, headers=b_headers)
            assert separate.status_code == 200
            assert separate.json()["accepted"] == 2
            conflict = await client.post(PATH, json=other, headers=a_headers)
            assert conflict.status_code == 409
            assert conflict.json()["pointer"] == "/spans/0"

            async with sessions() as db:
                traces = (await db.scalars(sa.select(Trace))).all()
                span_rows = (await db.scalars(sa.select(Span))).all()
            assert {
                (
                    t.project_id,
                    t.span_count,
                    t.error_count,
                    t.input_tokens,
                    t.output_tokens,
                )
                for t in traces
            } == {
                (project_a, 2, 0, 31, 12),
                (project_a, 1, 1, 0, 0),
                (project_b, 2, 0, 31, 12),
            }
            child = next(
                row
                for row in span_rows
                if row.project_id == project_a and row.parent_span_id
            )
            root = next(
                row
                for row in span_rows
                if row.project_id == project_a and row.span_id == child.parent_span_id
            )
            assert child.trace_id == root.trace_id
            trace = next(
                t
                for t in traces
                if t.project_id == project_a and t.trace_id == root.trace_id
            )
            assert trace.started_at == root.started_at < child.started_at
            assert root.input_tokens is None and root.events is None
            assert child.attributes is None
            assert [event["name"] for event in child.events] == [
                "Queued",
                "Started",
                "Finished",
            ]
            redacted = next(row for row in span_rows if row.status == "error")
            assert redacted.input == redacted.output == {"state": "masked"}
            assert len(redacted.ingest_fingerprint) == 32

            changed_redacted = json.loads(sample("redacted.json"))
            changed_redacted["spans"][0]["output"]["value"] = (
                "changed synthetic capture"
            )
            response = await client.post(PATH, json=changed_redacted, headers=a_headers)
            assert response.status_code == 409

    asyncio.run(exercise())


@pytest.mark.parametrize("changed_trace", [False, True])
def test_pg_races_on_span_uniqueness(
    migrated_database, auth_settings, peppers, monkeypatch, changed_trace
):
    async def exercise():
        first = json.loads(sample())
        first["spans"] = first["spans"][:1]
        second = json.loads(sample())
        second["spans"] = second["spans"][:1]
        second["batch_id"] = str(uuid4())
        if changed_trace:
            second["spans"][0]["trace_id"] = str(uuid4())

        real_commit = ingest.commit_batch
        ready = asyncio.Event()
        arrivals = 0

        async def synchronized_commit(*args):
            nonlocal arrivals
            arrivals += 1
            if arrivals == 2:
                ready.set()
            await asyncio.wait_for(ready.wait(), timeout=10)
            return await real_commit(*args)

        monkeypatch.setattr(ingest, "commit_batch", synchronized_commit)
        async with (
            endpoint(migrated_database, auth_settings(), peppers, [uuid4()]) as (
                app,
                sessions,
                (headers,),
            ),
            AsyncClient(transport=ASGITransport(app=app), base_url=ORIGIN) as client,
        ):
            responses = await asyncio.wait_for(
                asyncio.gather(
                    client.post(PATH, json=first, headers=headers),
                    client.post(PATH, json=second, headers=headers),
                ),
                timeout=15,
            )
            assert sorted(response.status_code for response in responses) == [
                200,
                409 if changed_trace else 200,
            ]
            succeeded = [
                response.json() for response in responses if response.status_code == 200
            ]
            assert sum(body["accepted"] for body in succeeded) == 1
            assert sum(body["duplicates"] for body in succeeded) == (
                0 if changed_trace else 1
            )
            if changed_trace:
                rejected = next(
                    response for response in responses if response.status_code == 409
                )
                assert rejected.json()["code"] == "span_conflict"
            async with sessions() as db:
                stored = (await db.scalars(sa.select(Span))).one()
                trace = (await db.scalars(sa.select(Trace))).one()
                assert stored.trace_id == trace.trace_id
                assert (
                    trace.span_count,
                    trace.error_count,
                    trace.input_tokens,
                    trace.output_tokens,
                ) == (1, 0, 31, 12)

    asyncio.run(exercise())


def test_pg_response_loss_after_commit_is_retryable(
    migrated_database, auth_settings, peppers
):
    class DropResponse(ASGITransport):
        async def handle_async_request(self, request):
            response = await super().handle_async_request(request)
            assert response.status_code == 200
            await response.aclose()
            raise ReadError("synthetic response loss", request=request)

    async def exercise():
        async with endpoint(migrated_database, auth_settings(), peppers, [uuid4()]) as (
            app,
            sessions,
            (headers,),
        ):
            raw = sample()
            async with AsyncClient(
                transport=DropResponse(app=app), base_url=ORIGIN
            ) as client:
                with pytest.raises(ReadError, match="synthetic response loss"):
                    await client.post(PATH, content=raw, headers=headers)
            async with sessions() as db:
                before = (
                    await db.execute(sa.select(Trace.span_count, Trace.updated_at))
                ).one()
                assert before.span_count == 2
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url=ORIGIN
            ) as client:
                retry = await client.post(PATH, content=raw, headers=headers)
            assert retry.status_code == 200
            assert retry.json() == {
                "batch_id": json.loads(raw)["batch_id"],
                "accepted": 0,
                "duplicates": 2,
            }
            async with sessions() as db:
                assert (
                    await db.execute(sa.select(Trace.span_count, Trace.updated_at))
                ).one() == before

    asyncio.run(exercise())


def test_pg_upgrade_with_legacy_rows_fails_closed_on_retry(
    fresh_database, alembic_config, auth_settings, peppers, db_connect
):
    command.upgrade(alembic_config, "0003_sessions")
    project = uuid4()
    first_span = json.loads(sample())["spans"][0]
    trace_id = UUID(first_span["trace_id"])

    async def seed():
        async with db_connect(fresh_database) as connection, connection.begin():
            await connection.execute(
                sa.insert(Project).values(id=project, name="Synthetic legacy project")
            )
            await connection.execute(
                sa.text("""
                INSERT INTO traces (project_id, trace_id, started_at, span_count)
                VALUES (:project, :trace, '2026-01-05T00:00:00Z', 1)
            """),
                {"project": project, "trace": trace_id},
            )
            await connection.execute(
                sa.text("""
                INSERT INTO spans (project_id, trace_id, span_id, name, kind, status, started_at, duration_ns, capture_policy_version)
                VALUES (:project, :trace, :span, 'Synthetic legacy span', 'model', 'success', '2026-01-05T00:00:00Z', 1, 1)
            """),
                {
                    "project": project,
                    "trace": trace_id,
                    "span": UUID(first_span["span_id"]),
                },
            )

    asyncio.run(seed())
    command.upgrade(alembic_config, "head")

    async def exercise():
        engine = create_async_engine(fresh_database, hide_parameters=True)
        sessions = create_session_factory(engine)
        try:
            async with sessions.begin() as db:
                issued = await IngestKeyService(peppers).create(db, project)
            app = create_app(
                settings=auth_settings(), peppers=peppers, session_factory=sessions
            )
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url=ORIGIN
            ) as client:
                response = await client.post(
                    PATH,
                    content=sample(),
                    headers={
                        "Authorization": f"Bearer {issued.key}",
                        "Content-Type": "application/json",
                    },
                )
            assert response.status_code == 409
            assert response.json()["pointer"] == "/spans/0"
            async with sessions() as db:
                stored = (await db.scalars(sa.select(Span))).one()
                assert stored.ingest_fingerprint is None
                assert await db.scalar(sa.select(Trace.span_count)) == 1
        finally:
            await engine.dispose()

    asyncio.run(exercise())
