"""Retention, trace deletion and tombstones on PostgreSQL 16."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy.exc import DBAPIError

from app.cli import _parser, main
from app.db.models import (
    Dataset,
    DatasetCaptureContent,
    DatasetCase,
    DatasetRevision,
    DeletedSpan,
    EvalResult,
    EvalRun,
    EvalRunOutput,
    EvalSummary,
    Job,
    Membership,
    Project,
    ProjectJobBudget,
    ReplayResult,
    RetentionEvent,
    Span,
    SpanSearchText,
    Trace,
    TraceDeletion,
)
from app.ingest.errors import IngestError
from app.ingest.search_text import lock_search_project
from app.ingest.storage import commit_batch
from app.ingest.validation import Batch
from app.jobs.service import JobIntent, JobService
from app.read.cursors import utc_text
from app.retention import MAX_BATCH_SIZE, reconcile_trace, sweep
from tests.db.test_eval_runs_db import (
    ORIGIN,
    body,
    capture_case,
    dashboard,
    drain,
    headers,
    make_revision,
    run_one,
    scope,
    status,
    submit,
    synthetic,
)
from tests.db.test_ingest_db import endpoint as ingest_endpoint
from tests.db.test_replay_db import confirm, ready
from tests.db.test_replay_db import dashboard as replay_dashboard
from tests.test_otlp import PATH as OTLP_PATH
from tests.test_otlp import fixture_json

DERIVED = (
    Trace,
    Span,
    SpanSearchText,
    DatasetCaptureContent,
    EvalRun,
    EvalRunOutput,
    EvalResult,
    EvalSummary,
    Job,
)


def span(trace_id=None, span_id=None, *, age_days=0, output="synthetic answer"):
    started = datetime.now(UTC) - timedelta(days=age_days)
    return {
        "trace_id": str(trace_id or uuid4()),
        "span_id": str(span_id or uuid4()),
        "parent_span_id": None,
        "started_at": utc_text(started),
        "name": "Synthetic model",
        "kind": "model",
        "status": "success",
        "duration_ns": 1,
        "capture_policy_version": 1,
        "input": {"state": "captured", "value": "synthetic prompt"},
        "output": {"state": "captured", "value": output},
    }


async def send(sessions, project, *spans):
    return await commit_batch(sessions, project, Batch(str(uuid4()), list(spans)))


async def rows(sessions, table, project):
    async with sessions() as db:
        return await db.scalar(
            sa.select(sa.func.count())
            .select_from(table)
            .where(table.project_id == project)
        )


async def snapshot(sessions, project):
    return {table.__name__: await rows(sessions, table, project) for table in DERIVED}


async def run_sweep(sessions, project, data_class, *, days=None, limit=1):
    """Run one transaction per batch until idle, as the operator command does."""
    batches = []
    for _ in range(200):
        async with sessions.begin() as db:
            processed = await sweep(db, project, data_class, days=days, limit=limit)
        if not processed:
            return batches
        batches.append(processed)
    raise AssertionError("sweep did not become idle")


async def remove(client, project, trace_id, request_headers):
    return await client.delete(
        f"/v1/projects/{project}/traces/{trace_id}", headers=request_headers
    )


async def age(sessions, table, project, days, *conditions):
    """Backdate rows as the owner. Triggers stay off only for this statement."""
    async with sessions.begin() as db:
        await db.execute(sa.text("SET LOCAL session_replication_role = replica"))
        column = "completed_at" if table is TraceDeletion else "created_at"
        column = {RetentionEvent: "occurred_at", DeletedSpan: "deleted_at"}.get(
            table, column
        )
        await db.execute(
            sa.update(table)
            .where(table.project_id == project, *conditions)
            .values({column: datetime.now(UTC) - timedelta(days=days)})
        )


def test_only_an_admin_session_marks_a_trace_of_its_own_project(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home, other = env.projects["home"], env.projects["other"]
            doomed, foreign = uuid4(), uuid4()
            await send(env.owner, home, span(doomed))
            await send(env.owner, other, span(foreign))
            async with env.peer("admin") as admin:
                denied = [
                    await remove(env.client, home, doomed, headers()),
                    await remove(admin, other, foreign, headers("admin")),
                    await remove(admin, home, doomed, {}),
                    await remove(
                        admin,
                        home,
                        doomed,
                        headers("admin") | {"Origin": "https://attacker.test"},
                    ),
                    await remove(
                        admin,
                        home,
                        doomed,
                        headers("admin") | {"X-CSRF-Token": "0" * 64},
                    ),
                ]
                assert [r.status_code for r in denied] == [403] * 5
                crossed = await remove(admin, home, foreign, headers("admin"))
                assert crossed.status_code == 404
                for bad in (uuid4(), "not-a-uuid"):
                    missing = await remove(admin, home, bad, headers("admin"))
                    assert missing.status_code == 404
                assert await rows(env.owner, TraceDeletion, home) == 0
                for _ in range(2):
                    accepted = await remove(admin, home, doomed, headers("admin"))
                    assert accepted.status_code == 202, accepted.text
            async with env.owner() as db:
                marker = await db.get(TraceDeletion, (home, doomed))
                assert marker.actor_id == env.ids["admin"]
                assert marker.reason == "request" and marker.completed_at is None
            assert await rows(env.owner, TraceDeletion, other) == 0

    asyncio.run(exercise())


def test_marked_trace_is_hidden_then_purged_in_batches_without_touching_others(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home, other = env.projects["home"], env.projects["other"]
            kept = {}
            for project in (other, home):
                capture = await capture_case(env, project)
                dataset, revision = await make_revision(
                    env, project, capture, synthetic("a")
                )
                payload = body(dataset, revision, {1: "captured answer", 2: "a"})
                await run_one(env, project, payload, f"done-{project.hex}")
                queued = await submit(env, project, payload, f"wait-{project.hex}")
                assert queued.status_code == 202, queued.text
                kept[project] = capture, dataset, revision, queued.json()
            capture, dataset, revision, queued = kept[home]
            trace_id = UUID(capture["source_trace_id"])
            untouched = await snapshot(env.owner, other)
            async with env.peer("admin") as admin:
                accepted = await remove(admin, home, trace_id, headers("admin"))
                assert accepted.status_code == 202

            # Hidden before any cleanup batch runs.
            now = datetime.now(UTC)
            window = {
                "started_from": utc_text(now - timedelta(days=1)),
                "started_before": utc_text(now + timedelta(days=1)),
            }
            listed = await env.client.get("/v1/traces", params=scope(home) | window)
            assert listed.status_code == 200, listed.text
            assert str(trace_id) not in listed.text
            detail = await env.client.get(f"/v1/traces/{trace_id}", params=scope(home))
            assert detail.status_code == 404, detail.text
            view = f"/v1/datasets/{dataset}/revisions/{revision}"
            case = (await env.client.get(view, params=scope(home))).json()["cases"][0]
            assert case["lineage_status"] == "tombstoned" and "input" not in case
            hidden = await status(env, home, queued["eval_run_id"])
            assert hidden.status_code == 404

            batches = await run_sweep(env.owner, home, "deletions", limit=1)
            assert len(batches) > 3 and set(batches) == {1}
            assert await run_sweep(env.owner, home, "deletions") == []
            left = await snapshot(env.owner, home)
            assert left == dict.fromkeys(left, 0)
            assert await snapshot(env.owner, other) == untouched
            async with env.owner() as db:
                marker = await db.get(TraceDeletion, (home, trace_id))
                assert marker.completed_at is not None
                deleted = await db.get(
                    DeletedSpan, (home, UUID(capture["source_span_id"]))
                )
                assert deleted is not None
                events = list(await db.scalars(sa.select(RetentionEvent)))
                assert events and {e.project_id for e in events} == {home}
                assert {e.data_class for e in events} == {"deletions"}
            # The case stays as a content-free tombstone.
            assert await rows(env.owner, DatasetCase, home) == 2
            case = (await env.client.get(view, params=scope(home))).json()["cases"][0]
            assert case["lineage_status"] == "tombstoned"

    asyncio.run(exercise())


def test_late_delivery_cannot_bring_a_deleted_trace_back(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home, other = env.projects["home"], env.projects["other"]
            trace_id, span_id, live = uuid4(), uuid4(), uuid4()
            original = span(trace_id, span_id)
            await send(env.owner, home, original)
            await send(env.owner, other, original)
            async with env.peer("admin") as admin:
                await remove(admin, home, trace_id, headers("admin"))

            async def redeliver():
                # A retry, a new span of the trace and the old span ID elsewhere.
                return await send(
                    env.runtime,
                    home,
                    original,
                    span(trace_id),
                    span(live),
                )

            first = await redeliver()
            assert (first["accepted"], first["duplicates"]) == (1, 2)
            await run_sweep(env.owner, home, "deletions", limit=MAX_BATCH_SIZE)
            again = await redeliver()
            assert again["accepted"] == 1 and again["duplicates"] == 2
            moved = await send(env.runtime, home, span(uuid4(), span_id))
            assert (moved["accepted"], moved["duplicates"]) == (0, 1)
            only = await send(env.runtime, home, original)
            assert (only["accepted"], only["duplicates"]) == (0, 1)
            async with env.owner() as db:
                assert await db.get(Trace, (home, trace_id)) is None
                traces = set(
                    await db.scalars(
                        sa.select(Trace.trace_id).where(Trace.project_id == home)
                    )
                )
                assert traces == {live}
                assert await db.get(Trace, (other, trace_id)) is not None

    asyncio.run(exercise())


def test_deleting_during_an_evaluation_leaves_no_result(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home = env.projects["home"]
            capture = await capture_case(env, home)
            dataset, revision = await make_revision(env, home, capture)
            payload = body(dataset, revision, {1: "captured answer"})
            queued = await submit(env, home, payload, "during-000001")
            assert queued.status_code == 202
            async with env.peer("admin") as admin:
                await remove(admin, home, capture["source_trace_id"], headers("admin"))
            refused = await submit(env, home, payload, "during-000002")
            assert refused.status_code == 404, refused.text
            await drain(env, home)
            assert await rows(env.owner, EvalSummary, home) == 0
            await run_sweep(env.owner, home, "deletions")
            assert await rows(env.owner, Job, home) == 0
            assert await rows(env.owner, EvalRun, home) == 0

    asyncio.run(exercise())


def test_deleting_during_a_replay_stores_no_content(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with replay_dashboard(migrated_database, auth_settings(), peppers) as ctx:
            client, owner, _, projects, edits, gateway, _ = ctx
            home = projects["home"]
            grant = await ready(client, home, edits)
            gateway.release.clear()
            sending = asyncio.create_task(confirm(client, home, edits, grant))
            try:
                await asyncio.wait_for(gateway.started.wait(), 5)
                async with owner.begin() as db:
                    await reconcile_trace(db, home, UUID(edits["trace_id"]))
                await run_sweep(owner, home, "deletions")
            finally:
                gateway.release.set()
            assert (await sending).status_code == 202
            assert await rows(owner, ReplayResult, home) == 0
            assert await rows(owner, Span, home) == 0
            async with owner() as db:
                job = await db.scalar(sa.select(Job).where(Job.project_id == home))
                # The external call happened: the spend record survives.
                assert job.state == "succeeded"

    asyncio.run(exercise())


def test_expiry_hides_at_once_and_each_class_is_bounded_and_scoped(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home, other = env.projects["home"], env.projects["other"]
            old, fresh = uuid4(), uuid4()
            old_span = span(old, age_days=40)
            for project in (home, other):
                await send(env.owner, project, old_span, span(age_days=41))
                await send(env.owner, project, span(fresh))
                dataset, revision = await make_revision(env, project, synthetic("a"))
                payload = body(dataset, revision, {1: "a"})
                base = await run_one(env, project, payload, f"base-{project.hex}")
                await run_one(
                    env,
                    project,
                    payload | {"baseline_run_id": base["eval_run_id"]},
                    f"next-{project.hex}",
                )
            untouched = await snapshot(env.owner, other)

            # One batch marks one trace; the boundary already hides both.
            async with env.owner.begin() as db:
                assert await sweep(db, home, "traces", days=30, limit=1) == 1
            now = datetime.now(UTC)
            window = {
                "started_from": utc_text(now - timedelta(days=50)),
                "started_before": utc_text(now - timedelta(days=35)),
            }
            listed = await env.client.get("/v1/traces", params=scope(home) | window)
            assert listed.status_code == 200, listed.text
            assert str(old) not in listed.text
            gone = await env.client.get(f"/v1/traces/{old}", params=scope(home))
            assert gone.status_code == 404, gone.text
            there = await env.client.get(f"/v1/traces/{old}", params=scope(other))
            assert there.status_code == 200, there.text
            assert await rows(env.owner, Trace, home) == 3
            await run_sweep(env.owner, home, "traces", days=30)
            assert await rows(env.owner, Trace, home) == 1
            late = await send(env.runtime, home, span(age_days=35), old_span)
            assert (late["accepted"], late["duplicates"]) == (0, 2)
            async with env.owner() as db:
                boundary = (await db.get(Project, home)).ingest_before
            # A longer policy never moves the boundary back.
            await run_sweep(env.owner, home, "traces", days=300)
            async with env.owner() as db:
                assert (await db.get(Project, home)).ingest_before == boundary

            await age(env.owner, EvalRun, home, 40)
            await run_sweep(env.owner, home, "evaluations", days=30)
            for table in (EvalRun, EvalResult, EvalSummary, Job):
                assert await rows(env.owner, table, home) == 0, table
            assert await run_sweep(env.owner, home, "evaluations", days=30) == []

            await age(env.owner, DatasetRevision, home, 100)
            await age(env.owner, Dataset, home, 100)
            await run_sweep(env.owner, home, "datasets", days=90)
            for table in (Dataset, DatasetRevision, DatasetCase):
                assert await rows(env.owner, table, home) == 0, table

            # Markers outlive the policy window before they can be dropped.
            await age(env.owner, TraceDeletion, home, 100)
            await age(env.owner, DeletedSpan, home, 100)
            async with env.owner.begin() as db:
                await db.execute(
                    sa.update(Project)
                    .where(Project.id == home)
                    .values(ingest_before=datetime.now(UTC) - timedelta(days=200))
                )
            assert await run_sweep(env.owner, home, "markers", days=90) == []
            async with env.owner.begin() as db:
                await db.execute(
                    sa.update(Project)
                    .where(Project.id == home)
                    .values(ingest_before=boundary)
                )
            await run_sweep(env.owner, home, "markers", days=90)
            assert await rows(env.owner, TraceDeletion, home) == 0
            assert await rows(env.owner, DeletedSpan, home) == 0
            late = await send(env.runtime, home, old_span)
            assert late["accepted"] == 0

            await age(env.owner, RetentionEvent, home, 100)
            await run_sweep(env.owner, home, "audit", days=90)
            assert await rows(env.owner, RetentionEvent, home) == 0
            assert await snapshot(env.owner, other) == untouched
            assert await rows(env.owner, TraceDeletion, other) == 0

    asyncio.run(exercise())


async def queue_replay(runtime, project, actor, span_id, units=7):
    """A replay that is reserved and waiting, as no HTTP route leaves it."""

    async def allow(db, intent):
        return True

    intent = JobIntent(
        project, actor, "replay", UUID(str(span_id)), uuid4(), bytes(32), "USD", units
    )
    return await JobService(runtime, authorize=allow).enqueue(intent, str(uuid4()))


async def held(sessions, project):
    async with sessions() as db:
        return (await db.get(ProjectJobBudget, project)).held_units


def test_job_expiry_removes_only_old_settled_jobs(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with replay_dashboard(migrated_database, auth_settings(), peppers) as ctx:
            client, owner, _, projects, edits, _, _ = ctx
            home = projects["home"]
            grant = await ready(client, home, edits)
            assert (await confirm(client, home, edits, grant)).status_code == 202
            assert await run_sweep(owner, home, "jobs", days=30) == []
            waiting = await queue_replay(ctx[2], home, ctx[6], edits["span_id"])
            await age(owner, Job, home, 31)
            assert await run_sweep(owner, home, "jobs", days=30) == [1]
            async with owner() as db:
                assert list(await db.scalars(sa.select(Job.id))) == [waiting]
            assert await rows(owner, ReplayResult, home) == 0
            assert await held(owner, home) == 7

    asyncio.run(exercise())


def test_deleting_a_waiting_job_returns_its_reserved_budget(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with replay_dashboard(migrated_database, auth_settings(), peppers) as ctx:
            _, owner, runtime, projects, edits, gateway, actor = ctx
            home = projects["home"]
            before = await held(owner, home)
            await queue_replay(runtime, home, actor, edits["span_id"])
            assert await held(owner, home) == before + 7
            async with owner.begin() as db:
                await reconcile_trace(db, home, UUID(edits["trace_id"]))
            await run_sweep(owner, home, "deletions")
            assert await rows(owner, Job, home) == 0
            assert await held(owner, home) == before
            assert gateway.calls == []

    asyncio.run(exercise())


def test_restored_rows_are_removed_and_absent_traces_stay_blocked(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home = env.projects["home"]
            restored, absent = uuid4(), uuid4()
            await send(env.owner, home, span(restored))
            for trace_id in (restored, absent, restored):
                async with env.owner.begin() as db:
                    await reconcile_trace(db, home, trace_id)
            await run_sweep(env.owner, home, "deletions")
            assert await rows(env.owner, Trace, home) == 0
            late = await send(env.runtime, home, span(restored), span(absent))
            assert late["accepted"] == 0
            # A backup older than the cleanup brings the rows back.
            async with env.owner.begin() as db:
                db.add(
                    Trace(
                        project_id=home,
                        trace_id=restored,
                        started_at=datetime.now(UTC),
                    )
                )
            async with env.owner.begin() as db:
                await reconcile_trace(db, home, restored)
            await run_sweep(env.owner, home, "deletions")
            assert await rows(env.owner, Trace, home) == 0
            with pytest.raises(ValueError):
                async with env.owner.begin() as db:
                    await reconcile_trace(db, uuid4(), restored)

    asyncio.run(exercise())


def test_runtime_role_and_command_cannot_delete_by_accident(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home = env.projects["home"]
            for statement in (
                "DELETE FROM public.spans",
                "DELETE FROM public.traces",
                "DELETE FROM public.jobs",
                (
                    "INSERT INTO public.trace_deletions(project_id, trace_id, reason) "
                    f"VALUES ('{home}', '{uuid4()}', 'request')"
                ),
                "DELETE FROM public.trace_deletions",
                "UPDATE public.projects SET ingest_before = now()",
                "SELECT actor_id FROM public.trace_deletions",
                "SELECT * FROM public.retention_events",
            ):
                with pytest.raises(DBAPIError) as denied:
                    async with env.runtime.begin() as db:
                        await db.execute(sa.text(statement))
                assert denied.value.orig.sqlstate == "42501", statement
            async with env.owner() as db:
                public = await db.scalar(
                    sa.text(
                        "SELECT has_function_privilege('public', "
                        "'public.request_trace_deletion(uuid,uuid,uuid)', 'EXECUTE')"
                    )
                )
                assert public is False
            for data_class, days, limit in (
                ("traces", None, 1),
                ("traces", 0, 1),
                ("markers", 89, 1),
                ("deletions", 1, 1),
                ("traces", 30, MAX_BATCH_SIZE + 1),
                ("markers", 90, 1),
            ):
                with pytest.raises(ValueError):
                    async with env.owner.begin() as db:
                        await sweep(db, home, data_class, days=days, limit=limit)

    asyncio.run(exercise())
    base = ["retention", "--project-id", str(uuid4()), "--class", "traces"]
    with pytest.raises(SystemExit):
        _parser().parse_args(base)
    assert _parser().parse_args([*base, "--apply"]).apply


def test_every_age_class_needs_days_before_touching_the_database(monkeypatch, capsys):
    monkeypatch.delenv("NOINXTRACE_DATABASE_URL", raising=False)
    for data_class in (
        "traces",
        "datasets",
        "evaluations",
        "jobs",
        "markers",
        "audit",
    ):
        with pytest.raises(SystemExit) as refused:
            main(
                [
                    "retention",
                    "--project-id",
                    str(uuid4()),
                    "--class",
                    data_class,
                    "--apply",
                ]
            )
        assert refused.value.code == 2
        assert f"--days is required for --class {data_class}" in capsys.readouterr().err


def test_a_command_time_limit_says_the_batch_was_cancelled(
    migrated_database, auth_settings, peppers, monkeypatch, capsys
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home = env.projects["home"]
            url = migrated_database.render_as_string(hide_password=False)
            monkeypatch.setenv("NOINXTRACE_DATABASE_URL", url)
            command_line = [
                "retention",
                "--project-id",
                str(home),
                "--class",
                "deletions",
                "--apply",
            ]
            async with env.owner.begin() as db:
                await lock_search_project(db, home, shared=False)
                assert await asyncio.to_thread(main, command_line) == 1
            error = capsys.readouterr().err
            assert "time limit cancelled this batch" in error
            assert "database unavailable" not in error

    asyncio.run(exercise())


async def blocked(sessions, lock_type):
    """Wait until some transaction is queued behind a lock of this type."""
    for _ in range(100):
        async with sessions() as db:
            if await db.scalar(
                sa.text(
                    "SELECT count(*) FROM pg_locks "
                    "WHERE NOT granted AND locktype = :type"
                ),
                {"type": lock_type},
            ):
                return
        await asyncio.sleep(0.02)
    raise AssertionError("nothing is waiting")


def test_ingestion_concurrent_with_deletion_never_leaves_the_trace(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home = env.projects["home"]

            # The deletion commits first: the waiting batch discards its span.
            first, live = uuid4(), uuid4()
            await send(env.owner, home, span(first))
            async with env.owner.begin() as db:
                await reconcile_trace(db, home, first)
                sending = asyncio.create_task(
                    send(env.runtime, home, span(first), span(live))
                )
                await blocked(env.owner, "advisory")
            ack = await sending
            assert (ack["accepted"], ack["duplicates"]) == (1, 1)

            # The batch is in flight first: the deletion waits and then takes it.
            second = uuid4()
            await send(env.owner, home, span(second))
            async with env.peer("admin") as admin:
                async with env.owner.begin() as db:
                    await db.execute(
                        sa.select(Trace.trace_id)
                        .where(Trace.project_id == home, Trace.trace_id == second)
                        .with_for_update()
                    )
                    sending = asyncio.create_task(send(env.runtime, home, span(second)))
                    await blocked(env.owner, "transactionid")
                    removing = asyncio.create_task(
                        remove(admin, home, second, headers("admin"))
                    )
                    await blocked(env.owner, "advisory")
                assert (await sending)["accepted"] == 1
                assert (await removing).status_code == 202
            await run_sweep(env.owner, home, "deletions")
            async with env.owner() as db:
                assert set(await db.scalars(sa.select(Trace.trace_id))) == {live}
            assert await rows(env.owner, Span, home) == 1

    asyncio.run(exercise())


def test_membership_revoked_while_the_deletion_waits_is_refused(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home, doomed = env.projects["home"], uuid4()
            await send(env.owner, home, span(doomed))
            async with env.peer("admin") as admin:
                async with env.owner.begin() as db:
                    await lock_search_project(db, home, shared=False)
                    removing = asyncio.create_task(
                        remove(admin, home, doomed, headers("admin"))
                    )
                    await blocked(env.owner, "advisory")
                    await db.execute(
                        sa.delete(Membership).where(
                            Membership.project_id == home,
                            Membership.principal_id == env.ids["admin"],
                        )
                    )
                assert (await removing).status_code == 403
            assert await rows(env.owner, TraceDeletion, home) == 0

    asyncio.run(exercise())


def test_otlp_late_delivery_ingest_keys_and_lock_wait_over_http(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        project, live = uuid4(), span()
        async with (
            ingest_endpoint(
                migrated_database,
                auth_settings(otlp_enabled=True),
                peppers,
                [project],
            ) as (app, sessions, (key,)),
            AsyncClient(transport=ASGITransport(app=app), base_url=ORIGIN) as client,
        ):
            data = fixture_json()
            assert (
                await client.post(OTLP_PATH, json=data, headers=key)
            ).status_code == 200
            async with sessions() as db:
                trace_id = await db.scalar(sa.select(Trace.trace_id))
            refused = await remove(client, project, trace_id, key)
            assert refused.status_code in (401, 403), refused.text
            assert await rows(sessions, TraceDeletion, project) == 0

            async with sessions.begin() as db:
                await reconcile_trace(db, project, trace_id)
            await run_sweep(sessions, project, "deletions")
            late = await client.post(OTLP_PATH, json=data, headers=key)
            assert late.status_code == 200, late.text
            assert await rows(sessions, Span, project) == 0
            counter = b"noinxtrace_ingest_discarded_spans_total "
            assert counter + b"2\n" in app.state.metrics.exposition()

            batch = {
                "schema_version": 1,
                "batch_id": str(uuid4()),
                "spans": [span(trace_id), live],
            }
            answer = await client.post("/v1/ingest", json=batch, headers=key)
            assert answer.status_code == 200, answer.text
            assert answer.json() == {
                "batch_id": batch["batch_id"],
                "accepted": 1,
                "duplicates": 1,
            }
            assert counter + b"3\n" in app.state.metrics.exposition()

            batch["spans"] = [span()]
            async with sessions.begin() as db:
                await lock_search_project(db, project, shared=False)
                busy = await client.post("/v1/ingest", json=batch, headers=key)
                assert busy.status_code == 503, busy.text
                assert busy.headers["retry-after"] == "5"
                assert busy.json()["code"] == "temporarily_unavailable"
                # Only the lock held here is left: the refused request freed
                # its admission slots.
                assert (
                    await db.scalar(
                        sa.text(
                            "SELECT count(*) FROM pg_locks WHERE locktype = "
                            "'advisory' AND database = (SELECT oid FROM "
                            "pg_database WHERE datname = current_database())"
                        )
                    )
                    == 1
                )
            assert await rows(sessions, Span, project) == 1
            assert await rows(sessions, Trace, project) == 1
            retried = await client.post("/v1/ingest", json=batch, headers=key)
            assert retried.json()["accepted"] == 1

    asyncio.run(exercise())


def test_a_repeated_span_id_with_other_content_conflicts_even_if_discarded(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home, doomed = env.projects["home"], uuid4()
            await send(env.owner, home, span(doomed))
            async with env.owner.begin() as db:
                await reconcile_trace(db, home, doomed)
                await sweep(db, home, "traces", days=30, limit=1)
            for original in (span(doomed), span(age_days=40)):
                changed = original | {"name": "Other synthetic name"}
                with pytest.raises(IngestError) as conflict:
                    await send(env.runtime, home, original, changed)
                assert conflict.value.status == 409
                assert conflict.value.code == "span_conflict"
                assert conflict.value.pointer == "/spans/1"
                same = await send(env.runtime, home, original, original)
                assert (same["accepted"], same["duplicates"]) == (0, 2)

    asyncio.run(exercise())


def test_a_baseline_outlives_every_run_that_compares_against_it(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home = env.projects["home"]
            dataset, revision = await make_revision(
                env, home, synthetic("a"), synthetic("b")
            )
            payload = body(dataset, revision, {1: "a", 2: "b"})
            base = await run_one(env, home, payload, "base-000001")
            against = payload | {"baseline_run_id": base["eval_run_id"]}
            newer = await run_one(env, home, against, "next-000001")
            await age(
                env.owner,
                EvalRun,
                home,
                40,
                EvalRun.id == UUID(base["eval_run_id"]),
            )
            assert await run_sweep(env.owner, home, "evaluations", days=30) == []
            assert await rows(env.owner, EvalRun, home) == 2
            kept = await status(env, home, newer["eval_run_id"])
            assert kept.json()["baseline_run_id"] == base["eval_run_id"]

            await age(env.owner, EvalRun, home, 40)
            # Child first, then the baseline, each one whole.
            batches = await run_sweep(
                env.owner, home, "evaluations", days=30, limit=MAX_BATCH_SIZE
            )
            assert batches == [1, 1]
            for table in (EvalRun, EvalRunOutput, EvalResult, EvalSummary, Job):
                assert await rows(env.owner, table, home) == 0, table

            # A finished run holds two results; its candidate outputs are gone.
            for limit, expected in ((3, [1, 1]), (4, [2])):
                for number in range(2):
                    await run_one(env, home, payload, f"size-{limit}-{number:06}")
                await age(env.owner, EvalRun, home, 40)
                got = await run_sweep(
                    env.owner, home, "evaluations", days=30, limit=limit
                )
                assert got == expected

    asyncio.run(exercise())


def test_deleting_or_expiring_a_source_removes_newer_comparisons(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home, other = env.projects["home"], env.projects["other"]

            async def compare(project, case, tag):
                dataset, revision = await make_revision(env, project, case)
                payload = body(dataset, revision, {1: "captured answer"})
                base = await run_one(env, project, payload, f"base-{tag}")
                against = payload | {"baseline_run_id": base["eval_run_id"]}
                await run_one(env, project, against, f"next-{tag}")

            async def gone(project):
                for table in (EvalRun, EvalRunOutput, EvalResult, EvalSummary):
                    assert await rows(env.owner, table, project) == 0, table

            capture = await capture_case(env, home)
            await compare(home, capture, "deleted-01")
            async with env.owner.begin() as db:
                await reconcile_trace(db, home, UUID(capture["source_trace_id"]))
            await run_sweep(env.owner, home, "deletions")
            await gone(home)

            capture = await capture_case(env, other)
            await compare(other, capture, "expired-01")
            async with env.owner.begin() as db:
                await db.execute(
                    sa.update(Trace)
                    .where(Trace.project_id == other)
                    .values(started_at=datetime.now(UTC) - timedelta(days=40))
                )
            await run_sweep(env.owner, other, "traces", days=30)
            await gone(other)

            await compare(home, synthetic("captured answer"), "dataset-01")
            await age(env.owner, DatasetRevision, home, 100)
            await run_sweep(env.owner, home, "datasets", days=90)
            await gone(home)

    asyncio.run(exercise())


def test_the_audit_records_the_age_and_every_boundary_move(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home = env.projects["home"]
            for data_class in ("traces", "datasets"):
                async with env.owner.begin() as db:
                    assert await sweep(db, home, data_class, days=45, limit=1) == 0
            # Nothing moves and nothing is removed: nothing to record.
            async with env.owner.begin() as db:
                assert await sweep(db, home, "traces", days=300, limit=1) == 0
                assert await sweep(db, home, "jobs", days=30, limit=1) == 0
            async with env.owner.begin() as db:
                await reconcile_trace(db, home, uuid4())
            async with env.owner() as db:
                project = await db.get(Project, home)
                events = list(
                    await db.scalars(
                        sa.select(RetentionEvent).order_by(RetentionEvent.id)
                    )
                )
            assert [
                (event.data_class, event.removed, event.age_days, event.boundary)
                for event in events
            ] == [
                ("traces", 0, 45, project.ingest_before),
                ("datasets", 0, 45, project.dataset_before),
                ("reconcile", 0, None, None),
            ]

    asyncio.run(exercise())


def test_upgrade_keeps_existing_data_and_enables_no_expiry(
    fresh_database, alembic_config, db_connect
):
    project, trace_id = uuid4(), uuid4()
    command.upgrade(alembic_config, "0011_ingest_quota")

    async def run(statement):
        async with db_connect(fresh_database) as connection:
            result = await connection.exec_driver_sql(statement)
            values = result.all() if result.returns_rows else None
            await connection.commit()
            return values

    asyncio.run(
        run(f"INSERT INTO projects(id, name) VALUES ('{project}', 'Synthetic')")
    )
    asyncio.run(
        run(
            "INSERT INTO traces(project_id, trace_id, started_at) VALUES "
            f"('{project}', '{trace_id}', '2000-01-01Z')"
        )
    )
    command.upgrade(alembic_config, "head")
    assert asyncio.run(run("SELECT ingest_before, dataset_before FROM projects")) == [
        (None, None)
    ]
    assert asyncio.run(run("SELECT trace_id FROM traces")) == [(trace_id,)]
    assert asyncio.run(run("SELECT count(*) FROM trace_deletions")) == [(0,)]
    command.downgrade(alembic_config, "0011_ingest_quota")
    command.upgrade(alembic_config, "head")
    assert asyncio.run(run("SELECT trace_id FROM traces")) == [(trace_id,)]


def test_a_future_start_expires_by_its_last_write(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        project = uuid4()
        ahead, recent, past = uuid4(), uuid4(), uuid4()
        async with (
            ingest_endpoint(migrated_database, auth_settings(), peppers, [project]) as (
                app,
                sessions,
                (key,),
            ),
            AsyncClient(transport=ASGITransport(app=app), base_url=ORIGIN) as client,
        ):
            # Rows that an earlier release accepted, written past the route.
            for trace_id in (ahead, recent):
                await send(sessions, project, span(trace_id, age_days=-400))
            await send(sessions, project, span(past))
            batch = {
                "schema_version": 1,
                "batch_id": str(uuid4()),
                "spans": [span(), span(age_days=-2)],
            }
            refused = await client.post("/v1/ingest", json=batch, headers=key)
            assert refused.status_code == 422, refused.text
            assert refused.json()["pointer"] == "/spans/1/started_at"
            assert await rows(sessions, Trace, project) == 3

            assert await run_sweep(sessions, project, "traces", days=30) == []
            async with sessions.begin() as db:
                await db.execute(
                    sa.update(Trace)
                    .where(
                        Trace.project_id == project,
                        Trace.trace_id.in_((ahead, past)),
                    )
                    .values(updated_at=datetime.now(UTC) - timedelta(days=40))
                )
            assert await run_sweep(sessions, project, "traces", days=30)
            async with sessions() as db:
                kept = set(await db.scalars(sa.select(Trace.trace_id)))
            # An old write alone expires nothing that started in the past.
            assert kept == {recent, past}

    asyncio.run(exercise())
