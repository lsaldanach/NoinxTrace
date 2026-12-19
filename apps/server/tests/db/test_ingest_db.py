"""Exercise v1 ingestion against a disposable PostgreSQL 16 database."""

import asyncio
import json
from contextlib import asynccontextmanager
from io import StringIO
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from httpx2 import ASGITransport, AsyncClient, ReadError
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.ingest_keys import IngestKeyService
from app.db.models import Project, Span, Trace
from app.db.session import create_session_factory
from app.ingest import storage
from app.main import create_app

FIXTURES = (
    Path(__file__).resolve().parents[4] / "docs" / "contracts" / "v1" / "fixtures"
)
PATH = "/v1/ingest"
ORIGIN = "https://dashboard.test"


def sample(name="valid-nested.json"):
    return (FIXTURES / name).read_bytes()


class LockOverlap:
    """Hold one transaction until PostgreSQL reports it blocking the other."""

    def __init__(self):
        loop = asyncio.get_running_loop()
        self.holder_pid = loop.create_future()
        self.waiter_pid = loop.create_future()
        self.release = asyncio.Event()

    async def hold(self, db):
        self.holder_pid.set_result(await db.scalar(sa.select(sa.func.pg_backend_pid())))
        await self.release.wait()

    async def observe_waiter(self, db):
        self.waiter_pid.set_result(await db.scalar(sa.select(sa.func.pg_backend_pid())))

    async def post(self, client, sessions, headers, first, second):
        tasks = []

        async def exercise():
            tasks.append(
                asyncio.create_task(client.post(PATH, json=first, headers=headers))
            )
            holder = await self.holder_pid
            tasks.append(
                asyncio.create_task(client.post(PATH, json=second, headers=headers))
            )
            waiter = await self.waiter_pid
            assert waiter != holder
            async with sessions() as observer:
                while holder not in await observer.scalar(
                    sa.select(sa.func.pg_blocking_pids(waiter))
                ):
                    await asyncio.sleep(0.01)
            self.release.set()
            return await asyncio.gather(*tasks)

        try:
            return await asyncio.wait_for(exercise(), timeout=15)
        finally:
            self.release.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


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

        overlap = LockOverlap()
        insert_spans = storage._insert_spans
        lock_trace = storage._lock_trace

        async def hold_after_insert(db, *args):
            result = await insert_spans(db, *args)
            if not overlap.holder_pid.done():
                await overlap.hold(db)
            return result

        async def observe_second_transaction(db, *args):
            if overlap.holder_pid.done():
                await overlap.observe_waiter(db)
            await lock_trace(db, *args)

        monkeypatch.setattr(storage, "_insert_spans", hold_after_insert)
        monkeypatch.setattr(storage, "_lock_trace", observe_second_transaction)
        async with (
            endpoint(migrated_database, auth_settings(), peppers, [uuid4()]) as (
                app,
                sessions,
                (headers,),
            ),
            AsyncClient(transport=ASGITransport(app=app), base_url=ORIGIN) as client,
        ):
            original, retry = await overlap.post(
                client, sessions, headers, first, second
            )
            assert original.status_code == 200
            assert original.json()["accepted"] == 1
            assert original.json()["duplicates"] == 0
            if changed_trace:
                assert retry.status_code == 409
                assert retry.json()["code"] == "span_conflict"
            else:
                assert retry.status_code == 200
                assert retry.json()["accepted"] == 0
                assert retry.json()["duplicates"] == 1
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


def test_pg_opposite_trace_order_uses_same_lock_order(
    migrated_database, auth_settings, peppers, monkeypatch
):
    async def exercise():
        low, high = UUID(int=1), UUID(int=2)

        def batch(trace_ids):
            payload = json.loads(sample())
            payload["batch_id"] = str(uuid4())
            for span, trace_id in zip(payload["spans"], trace_ids):
                span.update(
                    span_id=str(uuid4()), trace_id=str(trace_id), parent_span_id=None
                )
            return payload

        overlap = LockOverlap()
        lock_trace = storage._lock_trace
        first_session = None
        first_order, second_order = [], []

        async def hold_first_trace(db, project_id, trace_id, start):
            nonlocal first_session
            if first_session is None:
                first_session = db
            order = first_order if db is first_session else second_order
            order.append(trace_id)
            if len(order) == 1 and db is not first_session:
                await overlap.observe_waiter(db)
            await lock_trace(db, project_id, trace_id, start)
            if len(order) == 1 and db is first_session:
                await overlap.hold(db)

        monkeypatch.setattr(storage, "_lock_trace", hold_first_trace)
        async with (
            endpoint(migrated_database, auth_settings(), peppers, [uuid4()]) as (
                app,
                sessions,
                (headers,),
            ),
            AsyncClient(transport=ASGITransport(app=app), base_url=ORIGIN) as client,
        ):
            responses = await overlap.post(
                client, sessions, headers, batch((low, high)), batch((high, low))
            )
            for response in responses:
                assert response.status_code == 200
                assert response.json()["accepted"] == 2
                assert response.json()["duplicates"] == 0
            assert first_order == second_order == [low, high]
            async with sessions() as db:
                traces = (await db.scalars(sa.select(Trace))).all()
                assert {trace.trace_id: trace.span_count for trace in traces} == {
                    low: 2,
                    high: 2,
                }
                assert (
                    await db.scalar(sa.select(sa.func.count()).select_from(Span)) == 4
                )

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


def test_fingerprint_migration_sql_releases_ddl_lock_before_validation(
    alembic_config, monkeypatch
):
    monkeypatch.setenv("NOINXTRACE_DATABASE_URL", "postgresql+asyncpg://localhost/test")
    output = StringIO()
    alembic_config.output_buffer = output
    command.upgrade(alembic_config, "0003_sessions:0004_ingest_fingerprint", sql=True)
    upgrade = output.getvalue()
    addition = upgrade.index("ADD CONSTRAINT ck_spans_ingest_fingerprint")
    not_valid = upgrade.index("NOT VALID;", addition)
    release = upgrade.index("COMMIT;", not_valid)
    validation = upgrade.index("VALIDATE CONSTRAINT ck_spans_ingest_fingerprint")
    assert addition < not_valid < release < validation

    output = StringIO()
    alembic_config.output_buffer = output
    command.downgrade(alembic_config, "0004_ingest_fingerprint:0003_sessions", sql=True)
    downgrade = output.getvalue()
    assert downgrade.index(
        "DROP CONSTRAINT ck_spans_ingest_fingerprint"
    ) < downgrade.index("DROP COLUMN ingest_fingerprint")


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
                assert (
                    await db.scalar(
                        sa.text("""
                    SELECT convalidated FROM pg_constraint
                    WHERE conrelid = 'spans'::regclass
                      AND conname = 'ck_spans_ingest_fingerprint'
                """)
                    )
                    is True
                )
        finally:
            await engine.dispose()

    asyncio.run(exercise())
    command.downgrade(alembic_config, "0003_sessions")

    async def check_downgrade():
        async with db_connect(fresh_database) as connection:
            columns = await connection.run_sync(
                lambda conn: sa.inspect(conn).get_columns("spans")
            )
            assert "ingest_fingerprint" not in {column["name"] for column in columns}
            constraints = await connection.run_sync(
                lambda conn: sa.inspect(conn).get_check_constraints("spans")
            )
            assert "ck_spans_ingest_fingerprint" not in {
                constraint["name"] for constraint in constraints
            }

    asyncio.run(check_downgrade())
