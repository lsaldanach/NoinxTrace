"""Regression runs through the mounted API, runtime grants and the offline command."""

import argparse
import asyncio
import json
import runpy
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.sessions import csrf_token, session_digest
from app.db.models import (
    BrowserSession,
    DatasetCaptureContent,
    DatasetRevision,
    EvalResult,
    EvalRun,
    EvalRunOutput,
    EvalSummary,
    Job,
    Membership,
    Principal,
    Project,
    ProjectJobBudget,
    TraceDeletion,
)
from app.db.session import create_session_factory
from app.evaluation import cli, runs
from app.evaluation import runner as runner_module
from app.evaluation.runner import EvalRunner
from app.ingest.search_text import set_search_enabled
from app.ingest.storage import commit_batch
from app.ingest.validation import Batch
from app.jobs.service import JobIntent, JobService
from app.main import create_app
from app.read.cursors import utc_text

ORIGIN = "https://dashboard.test"
TOKENS = {"actor": "A" * 43, "second": "B" * 43, "admin": "C" * 43}
ROOT = "/v1/eval-runs"
EXACT = {"version": 1, "kind": "exact_match"}


def headers(who="actor", **extra):
    return {"Origin": ORIGIN, "X-CSRF-Token": csrf_token(TOKENS[who]), **extra}


def scope(project):
    return {"project_id": str(project)}


@asynccontextmanager
async def dashboard(url, settings, peppers, *, autostart=False):
    owner = create_async_engine(url, hide_parameters=True)
    sessions = create_session_factory(owner)
    ids = {name: uuid4() for name in ("actor", "second", "admin")}
    now = datetime.now(UTC)
    projects = {
        name: uuid4() for name in ("home", "other", "viewer", "foreign", "nobudget")
    }
    role = f"eval_runtime_{uuid4().hex}"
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
                Project(id=pid, name="Synthetic", search_text_enabled=True)
                for pid in projects.values()
            )
            db.add_all(
                Principal(
                    id=pid,
                    username=f"fixture-{name}",
                    password_hash="$argon2id$fixture",
                    created_at=now,
                )
                for name, pid in ids.items()
            )
            await db.flush()
            memberships = [
                (ids["actor"], projects["home"], "operator"),
                (ids["actor"], projects["other"], "operator"),
                (ids["actor"], projects["viewer"], "viewer"),
                (ids["actor"], projects["nobudget"], "operator"),
                (ids["second"], projects["home"], "operator"),
                (ids["admin"], projects["home"], "admin"),
            ]
            db.add_all(
                Membership(
                    principal_id=pid, project_id=project, role=kind, created_at=now
                )
                for pid, project, kind in memberships
            )
            db.add_all(
                BrowserSession(
                    token_digest=session_digest(TOKENS[name]),
                    principal_id=pid,
                    created_at=now,
                    last_seen_at=now,
                    expires_at=now + timedelta(days=1),
                )
                for name, pid in ids.items()
            )
            db.add_all(
                ProjectJobBudget(project_id=pid, currency="USD", limit_units=0)
                for name, pid in projects.items()
                if name != "nobudget"
            )
        app = create_app(
            settings=settings,
            peppers=peppers,
            session_factory=runtime_sessions,
            evaluation_autostart=autostart,
        )
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url=ORIGIN
        ) as client:
            client.cookies.set(settings.session_cookie_name, TOKENS["actor"])

            @asynccontextmanager
            async def peer(who):
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url=ORIGIN
                ) as other:
                    other.cookies.set(settings.session_cookie_name, TOKENS[who])
                    yield other

            yield SimpleNamespace(
                client=client,
                peer=peer,
                owner=sessions,
                runtime=runtime_sessions,
                projects=projects,
                ids=ids,
                app=app,
                url=url,
                role=role,
            )
    finally:
        await runtime.dispose()
        async with owner.begin() as conn:
            await conn.exec_driver_sql(f"DROP OWNED BY {role}")
            await conn.exec_driver_sql(f"DROP ROLE {role}")
        await owner.dispose()


async def make_revision(env, project, *cases):
    created = await env.client.post(
        "/v1/datasets",
        params=scope(project),
        headers=headers(),
        json={"name": "Synthetic cases"},
    )
    assert created.status_code == 201, created.text
    dataset = created.json()["dataset_id"]
    revision = await env.client.post(
        f"/v1/datasets/{dataset}/revisions",
        params=scope(project),
        headers=headers(),
        json={"version": 1, "cases": list(cases)},
    )
    assert revision.status_code == 201, revision.text
    return dataset, revision.json()["revision_id"]


def synthetic(expected):
    return {
        "provenance": "synthetic",
        "input": {"question": "fixture"},
        "expected_output": expected,
    }


async def capture_case(env, project, output="captured answer"):
    trace_id, span_id = str(uuid4()), str(uuid4())
    span = {
        "trace_id": trace_id,
        "span_id": span_id,
        "parent_span_id": None,
        "started_at": utc_text(datetime.now(UTC)),
        "name": "Synthetic model",
        "kind": "model",
        "status": "success",
        "duration_ns": 1,
        "capture_policy_version": 1,
        "input": {"state": "captured", "value": "synthetic prompt"},
        "output": {"state": "captured", "value": output},
    }
    await commit_batch(env.owner, project, Batch(str(uuid4()), [span]))
    return {
        "provenance": "capture",
        "source_trace_id": trace_id,
        "source_span_id": span_id,
    }


def body(dataset, revision, outputs, *, evaluators=None, **extra):
    return {
        "dataset_id": dataset,
        "revision_id": revision,
        "candidate": {
            "label": "candidate-a",
            "outputs": [
                {"position": position, "output": output}
                for position, output in outputs.items()
            ],
        },
        "evaluators": evaluators or [EXACT],
        **extra,
    }


async def submit(env, project, payload, key, *, client=None, who="actor"):
    return await (client or env.client).post(
        ROOT,
        params=scope(project),
        headers=headers(who, **{"Idempotency-Key": key}),
        json=payload,
    )


async def status(env, project, run_id, *, client=None, **params):
    return await (client or env.client).get(
        f"{ROOT}/{run_id}", params=scope(project) | params
    )


async def drain(env, project, **options):
    runner = EvalRunner(env.runtime, **options)
    try:
        return await runner.drain(project)
    finally:
        await runner.aclose()


async def run_one(env, project, payload, key, **options):
    response = await submit(env, project, payload, key)
    assert response.status_code == 202, response.text
    await drain(env, project, **options)
    done = await status(env, project, response.json()["eval_run_id"])
    assert done.status_code == 200, done.text
    return done.json()


async def count(env, table):
    async with env.owner() as db:
        return await db.scalar(sa.select(sa.func.count()).select_from(table))


async def set_role(env, principal, project, role):
    async with env.owner.begin() as db:
        await db.execute(
            sa.update(Membership)
            .where(
                Membership.project_id == project,
                Membership.principal_id == env.ids[principal],
            )
            .values(role=role)
        )


def test_passing_baseline_regression_duplicate_and_paging(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home = env.projects["home"]
            dataset, revision = await make_revision(
                env, home, synthetic("a"), synthetic("b"), synthetic("c")
            )
            good = body(dataset, revision, {1: "a", 2: "b", 3: "c"})
            queued = await submit(env, home, good, "baseline-0001")
            assert queued.status_code == 202, queued.text
            assert queued.json()["state"] == "queued"
            assert queued.json()["outcome"] is None
            run_id = queued.json()["eval_run_id"]
            # A duplicate reaches the same run and queues nothing new.
            again = await submit(env, home, good, "baseline-0001")
            assert again.status_code == 202
            assert again.json()["eval_run_id"] == run_id
            changed = body(dataset, revision, {1: "a", 2: "b", 3: "x"})
            assert (
                await submit(env, home, changed, "baseline-0001")
            ).status_code == 409
            assert await count(env, Job) == 1
            assert await count(env, EvalRun) == 1
            assert await drain(env, home) == [UUID(run_id)]
            first = (await status(env, home, run_id)).json()
            assert first["state"] == "completed" and first["outcome"] == "passed"
            assert first["counts"] == {
                "pass": 3,
                "fail": 0,
                "error": 0,
                "skipped": 0,
                "regressed": 0,
            }
            assert first["expected_cases"] == 3 and first["reasons"] == []
            assert first["evaluators"] == [
                {"version": 1, "kind": "exact_match", "normalization": "none"}
            ]
            assert first["engine_version"] >= 1
            assert [case["outcome"] for case in first["cases"]] == ["pass"] * 3
            evaluation = first["cases"][0]["evaluations"][0]
            assert evaluation["kind"] == "exact_match" and evaluation["version"] == 1
            # Neither the candidate outputs nor the dataset values come back.
            assert "fixture" not in json.dumps(first)

            # An intentional regression against the passing baseline.
            bad = body(
                dataset, revision, {1: "a", 2: "WRONG", 3: "c"}, baseline_run_id=run_id
            )
            regressed = await run_one(env, home, bad, "regress-0001")
            assert regressed["outcome"] == "regressed"
            assert regressed["reasons"] == ["regressed_cases", "below_threshold"]
            assert regressed["counts"]["regressed"] == 1
            assert regressed["baseline_run_id"] == run_id
            assert [c["regressed"] for c in regressed["cases"]] == [False, True, False]
            assert regressed["cases"][1]["baseline_outcome"] == "pass"
            # Thresholds can accept a known regression, and the threshold is frozen.
            allowed = body(
                dataset,
                revision,
                {1: "a", 2: "WRONG", 3: "c"},
                baseline_run_id=run_id,
                thresholds={"min_pass_bp": 6000, "max_regressions": 1},
            )
            accepted = await run_one(env, home, allowed, "allow-00001")
            assert accepted["outcome"] == "passed"
            assert accepted["thresholds"] == {"min_pass_bp": 6000, "max_regressions": 1}

            # A failing run is never a baseline, and nothing is silently promoted.
            refused = body(
                dataset,
                revision,
                {1: "a", 2: "b", 3: "c"},
                baseline_run_id=regressed["eval_run_id"],
            )
            assert (await submit(env, home, refused, "promote-0001")).status_code == 409
            # A different evaluator configuration cannot reuse the baseline.
            other_config = body(
                dataset,
                revision,
                {1: "a", 2: "b", 3: "c"},
                evaluators=[{**EXACT, "normalization": "nfc"}],
                baseline_run_id=run_id,
            )
            assert (
                await submit(env, home, other_config, "config-0001")
            ).status_code == 409
            # Another revision cannot reuse it either.
            _, second_revision = await make_revision(
                env, home, synthetic("a"), synthetic("b"), synthetic("c")
            )
            other_revision = body(
                dataset, second_revision, {1: "a"}, baseline_run_id=run_id
            )
            assert (
                await submit(env, home, other_revision, "revision-001")
            ).status_code in {404, 409}
            # Unknown and foreign baselines look the same.
            unknown = body(dataset, revision, {1: "a"}, baseline_run_id=str(uuid4()))
            assert (await submit(env, home, unknown, "unknown-0001")).status_code == 409
            other = env.projects["other"]
            o_dataset, o_revision = await make_revision(env, other, synthetic("a"))
            foreign = body(o_dataset, o_revision, {1: "a"}, baseline_run_id=run_id)
            assert (
                await submit(env, other, foreign, "foreign-0001")
            ).status_code == 409
            assert (await status(env, other, run_id)).status_code == 404

            # Pages follow the position range.
            page = (await status(env, home, run_id, after=1, limit=1)).json()
            assert [case["position"] for case in page["cases"]] == [2]
            assert page["next_after"] == 2
            last = (await status(env, home, run_id, after=2, limit=5)).json()
            assert last["next_after"] is None
            for params in (
                {"after": "-1"},
                {"after": "50"},
                {"limit": "0"},
                {"limit": "51"},
                {"limit": "x"},
                {"extra": "1"},
            ):
                assert (await status(env, home, run_id, **params)).status_code == 400
            # Results exist exactly once per case and evaluator.
            async with env.owner() as db:
                stored = await db.scalar(
                    sa.select(sa.func.count())
                    .select_from(EvalResult)
                    .where(EvalResult.run_id == UUID(run_id))
                )
            assert stored == 3

    asyncio.run(exercise())


def test_missing_and_tombstoned_cases_stay_in_the_denominator(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home = env.projects["home"]
            capture = await capture_case(env, home)
            dataset, revision = await make_revision(
                env, home, synthetic("a"), capture, synthetic("c")
            )
            payload = body(dataset, revision, {1: "a", 2: "captured answer", 3: "c"})
            ok = await run_one(env, home, payload, "capture-0001")
            assert ok["outcome"] == "passed" and ok["counts"]["pass"] == 3
            assert await count(env, EvalRunOutput) == 0
            # A missing candidate output is skipped, counted and blocks a pass.
            partial = await run_one(
                env, home, body(dataset, revision, {1: "a", 3: "c"}), "partial-0001"
            )
            assert partial["outcome"] == "regressed"
            assert partial["reasons"] == ["incomplete", "below_threshold"]
            assert partial["counts"]["skipped"] == 1 and partial["expected_cases"] == 3
            assert partial["cases"][1]["evaluations"][0]["code"] == "missing_candidate"
            # Turning the text projection off purges the snapshot: a tombstone.
            queued = await submit(env, home, payload, "purge-queued-1")
            assert queued.status_code == 202
            assert await count(env, EvalRunOutput) == 3
            await set_search_enabled(env.owner, home, False)
            assert await count(env, EvalRunOutput) == 2
            after = await submit(env, home, payload, "purge-queued-2")
            assert after.status_code == 202
            assert await count(env, EvalRunOutput) == 4
            assert len(await drain(env, home)) == 2
            tomb = await run_one(env, home, payload, "tomb-000001")
            assert tomb["outcome"] == "regressed"
            assert tomb["reasons"] == ["incomplete", "below_threshold"]
            assert tomb["counts"] == {
                "pass": 2,
                "fail": 0,
                "error": 0,
                "skipped": 1,
                "regressed": 0,
            }
            assert tomb["cases"][1]["evaluations"][0]["code"] == "tombstoned"
            assert tomb["expected_cases"] == 3
            assert await count(env, EvalRunOutput) == 0
            assert (await status(env, home, ok["eval_run_id"])).json() == ok

    asyncio.run(exercise())


def test_purging_one_snapshot_discards_only_its_candidate(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home = env.projects["home"]
            capture = await capture_case(env, home)
            dataset, revision = await make_revision(env, home, capture, synthetic("a"))
            queued = await submit(
                env,
                home,
                body(dataset, revision, {1: "captured answer", 2: "a"}),
                "purge-single",
            )
            assert queued.status_code == 202
            assert await count(env, EvalRunOutput) == 2
            async with env.owner.begin() as db:
                await db.execute(sa.delete(DatasetCaptureContent))
                remaining = (await db.scalars(sa.select(EvalRunOutput.position))).all()
            assert remaining == [2]
            await drain(env, home)
            done = (await status(env, home, queued.json()["eval_run_id"])).json()
            assert done["cases"][0]["evaluations"][0]["code"] == "tombstoned"
            assert done["cases"][1]["outcome"] == "pass"
            assert await count(env, EvalRunOutput) == 0

    asyncio.run(exercise())


def test_scope_roles_origin_csrf_and_input_bounds(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home = env.projects["home"]
            dataset, revision = await make_revision(env, home, synthetic("a"))
            good = body(dataset, revision, {1: "a"})
            for name in ("viewer", "foreign", "other"):
                response = await submit(env, env.projects[name], good, "scope-00001")
                assert response.status_code == 404, name
            # No budget row is a refusal, not a free pass.
            nobudget = await submit(env, env.projects["nobudget"], good, "budget-0001")
            assert nobudget.status_code == 409
            # The dataset and the revision must belong together in this project.
            wrong = body(str(uuid4()), revision, {1: "a"})
            assert (await submit(env, home, wrong, "dataset-0001")).status_code == 404
            absent = body(dataset, str(uuid4()), {1: "a"})
            assert (await submit(env, home, absent, "rev-000001")).status_code == 404
            session = {"X-CSRF-Token": csrf_token(TOKENS["actor"])}
            key = {"Idempotency-Key": "origin-00001"}
            for bad_headers in (
                {"Origin": ORIGIN} | key,
                {"Origin": "https://other.test"} | session | key,
                session | key,
            ):
                response = await env.client.post(
                    ROOT, params=scope(home), headers=bad_headers, json=good
                )
                assert response.status_code == 403
            for value in (
                None,
                "short",
                "x" * 129,
                "bad key with spaces",
                "bad/key/001",
            ):
                extra = {} if value is None else {"Idempotency-Key": value}
                response = await env.client.post(
                    ROOT, params=scope(home), headers=headers(**extra), json=good
                )
                assert response.status_code == 400, value
            response = await env.client.post(
                ROOT,
                params=scope(home) | {"debug": "1"},
                headers=headers(**key),
                json=good,
            )
            assert response.status_code == 400
            hostile = [
                body(dataset, revision, {2: "a"}),  # beyond the revision
                body(dataset, revision, {1: "sk-" + "a" * 24}),  # credential shape
                body(dataset, revision, {1: "a"}, evaluators=[{"kind": "model_judge"}]),
                body(
                    dataset,
                    revision,
                    {1: "a"},
                    evaluators=[
                        {"version": 1, "kind": "bounded_regex", "pattern": "a"},
                        {"version": 1, "kind": "bounded_regex", "pattern": "b"},
                    ],
                ),
                {**good, "model": "paid-model"},
                {**good, "url": "https://example.invalid"},
                {**good, "thresholds": {"max_regressions": 51}},
            ]
            for index, payload in enumerate(hostile):
                response = await submit(env, home, payload, f"hostile-{index:04d}")
                assert response.status_code == 400, (index, response.text)
            json_headers = headers(**{"Content-Type": "application/json"})
            oversized = await env.client.post(
                ROOT,
                params=scope(home),
                headers=json_headers | {"Idempotency-Key": "oversize-001"},
                content=b'{"x":"' + b"a" * 300_000 + b'"}',
            )
            assert oversized.status_code == 413
            malformed = await env.client.post(
                ROOT,
                params=scope(home),
                headers=json_headers | {"Idempotency-Key": "malformed-01"},
                content=b"{not json",
            )
            assert malformed.status_code == 400
            # Nothing hostile was stored.
            assert await count(env, EvalRun) == 0
            assert await count(env, Job) == 0

            run = await submit(env, home, good, "ok-000000001")
            assert run.status_code == 202
            run_id = run.json()["eval_run_id"]
            await set_role(env, "second", home, "viewer")
            async with env.peer("second") as viewer:
                # A viewer reads the verdict but can neither submit nor cancel.
                assert (
                    await status(env, home, run_id, client=viewer)
                ).status_code == 200
                denied = await submit(
                    env, home, good, "viewer-00001", client=viewer, who="second"
                )
                assert denied.status_code == 404
                cancel = await viewer.post(
                    f"{ROOT}/{run_id}/cancel",
                    params=scope(home),
                    headers=headers("second"),
                )
                assert cancel.status_code == 404
            assert (await status(env, env.projects["other"], run_id)).status_code == 404
            assert (await status(env, home, str(uuid4()))).status_code == 404
            assert (await status(env, home, "not-a-uuid")).status_code == 404
            assert (await status(env, home, run_id.upper())).status_code == 404

    asyncio.run(exercise())


def test_rejects_credentials_in_decoded_strings_keys_and_viewer_metadata(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home = env.projects["home"]
            dataset, revision = await make_revision(env, home, synthetic("a"))
            marker = "sk-" + "a" * 20
            attempts = [
                body(dataset, revision, {1: {"data": ["x\n" + marker]}}),
                body(dataset, revision, {1: {"data": [{"x\n" + marker: 0}]}}),
                body(dataset, revision, {1: {"data": [{"Pass_Word": {"value": 0}}]}}),
                body(dataset, revision, {1: "a"}),
                body(
                    dataset,
                    revision,
                    {1: "a"},
                    evaluators=[
                        {"kind": "bounded_regex", "version": 1, "pattern": marker}
                    ],
                ),
            ]
            attempts[3]["candidate"]["label"] = marker
            for index, attempt in enumerate(attempts):
                response = await submit(env, home, attempt, f"filter-{index:04d}")
                assert response.status_code == 400
                assert marker not in response.text
            assert await count(env, EvalRun) == 0
            assert await count(env, EvalRunOutput) == 0

    asyncio.run(exercise())


def test_per_actor_and_project_active_limits(migrated_database, auth_settings, peppers):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home = env.projects["home"]
            dataset, revision = await make_revision(env, home, synthetic("a"))
            good = body(dataset, revision, {1: "a"})
            for index in range(3):
                response = await submit(env, home, good, f"quota-{index:05d}")
                assert response.status_code == 202
            denied = await submit(env, home, good, "quota-00009")
            assert denied.status_code == 429
            assert "retry-after" in denied.headers
            # A repeat of an accepted request is not new work.
            assert (await submit(env, home, good, "quota-00000")).status_code == 202
            # The project cap applies across actors.
            async with env.peer("second") as second:
                for index in range(3):
                    response = await submit(
                        env,
                        home,
                        good,
                        f"second-{index:04d}",
                        client=second,
                        who="second",
                    )
                    assert response.status_code == 202, response.text
                over = await submit(
                    env, home, good, "admin-000001", client=second, who="second"
                )
                assert over.status_code == 429
            assert await count(env, EvalRun) == 6

    asyncio.run(exercise())


def test_cancelled_history_has_an_actor_share_and_wakes_on_quota(
    migrated_database, auth_settings, peppers, monkeypatch
):
    monkeypatch.setattr(runs, "MAX_RUNS_PER_ACTOR", 2)
    monkeypatch.setattr(runs, "MAX_RUNS_PER_PROJECT", 3)

    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home = env.projects["home"]
            dataset, revision = await make_revision(env, home, synthetic("a"))
            good = body(dataset, revision, {1: "a"})
            for index in range(2):
                response = await submit(env, home, good, f"stored-{index:04d}")
                assert response.status_code == 202
                run_id = response.json()["eval_run_id"]
                cancelled = await env.client.post(
                    f"{ROOT}/{run_id}/cancel", params=scope(home), headers=headers()
                )
                assert cancelled.status_code == 200
            wakes = []
            env.app.state.eval_runner = SimpleNamespace(wake=wakes.append)
            assert (await submit(env, home, good, "stored-over")).status_code == 429
            assert wakes == [home]
            assert (await submit(env, home, good, "stored-0000")).status_code == 202
            async with env.peer("second") as second:
                accepted = await submit(
                    env, home, good, "stored-peer-1", client=second, who="second"
                )
                denied = await submit(
                    env, home, good, "stored-peer-2", client=second, who="second"
                )
            assert accepted.status_code == 202
            assert denied.status_code == 429
            assert await count(env, EvalRun) == 3

    asyncio.run(exercise())


def test_evaluation_drain_only_claims_evaluation_jobs(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home = env.projects["home"]
            actor = env.ids["actor"]
            now = datetime.now(UTC) - timedelta(minutes=5)

            async def authorized(db, intent):
                return True

            replay = JobService(env.runtime, authorize=authorized, clock=lambda: now)
            intent = JobIntent(
                home, actor, "replay", uuid4(), uuid4(), b"x" * 32, "USD", 0
            )
            # Model the replay queue states with the job service. No provider is called.
            dispatching = await replay.enqueue(intent, "replay-dispatch")
            lease, _ = await replay.claim(home, operation="replay")
            assert await replay.begin_dispatch(lease)
            leased = await replay.enqueue(intent, "replay-leased")
            await replay.claim(home, operation="replay")
            queued = await replay.enqueue(intent, "replay-queued")
            dataset, revision = await make_revision(env, home, synthetic("a"))
            done = await run_one(
                env, home, body(dataset, revision, {1: "a"}), "eval-mixed-01"
            )
            assert done["outcome"] == "passed"
            assert not await replay.cancel_queued(home, queued, operation="evaluation")
            for job_id, state in (
                (dispatching, "dispatching"),
                (leased, "leased"),
                (queued, "queued"),
            ):
                assert (await replay.get(home, actor, job_id)).state == state

    asyncio.run(exercise())


def test_cancel_and_revoked_actor(migrated_database, auth_settings, peppers):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home = env.projects["home"]
            dataset, revision = await make_revision(env, home, synthetic("a"))
            good = body(dataset, revision, {1: "a"})
            first = (await submit(env, home, good, "cancel-00001")).json()[
                "eval_run_id"
            ]
            # Another operator cannot cancel it. A missing CSRF header cannot either.
            async with env.peer("second") as second:
                denied = await second.post(
                    f"{ROOT}/{first}/cancel",
                    params=scope(home),
                    headers=headers("second"),
                )
                assert denied.status_code == 404
            bare = await env.client.post(f"{ROOT}/{first}/cancel", params=scope(home))
            assert bare.status_code == 403
            cancelled = await env.client.post(
                f"{ROOT}/{first}/cancel", params=scope(home), headers=headers()
            )
            assert cancelled.status_code == 200, cancelled.text
            assert cancelled.json()["state"] == "cancelled"
            assert cancelled.json()["outcome"] == "cancelled"
            assert cancelled.json()["counts"] is None
            assert await count(env, EvalRunOutput) == 0
            repeat = await env.client.post(
                f"{ROOT}/{first}/cancel", params=scope(home), headers=headers()
            )
            assert repeat.status_code == 409
            assert await drain(env, home) == []
            assert await count(env, EvalSummary) == 0
            # An admin can cancel another operator's queued run.
            second_run = (await submit(env, home, good, "cancel-00002")).json()[
                "eval_run_id"
            ]
            async with env.peer("admin") as admin:
                done = await admin.post(
                    f"{ROOT}/{second_run}/cancel",
                    params=scope(home),
                    headers=headers("admin"),
                )
                assert done.status_code == 200 and done.json()["state"] == "cancelled"

            # A claimed run cannot be cancelled through the API.
            third = (await submit(env, home, good, "cancel-00003")).json()[
                "eval_run_id"
            ]
            runner = EvalRunner(env.runtime, lease_seconds=30)
            try:
                claimed = await runner.jobs.claim(home, operation="evaluation")
                assert claimed is not None
                late = await env.client.post(
                    f"{ROOT}/{third}/cancel", params=scope(home), headers=headers()
                )
                assert late.status_code == 409
                assert (await status(env, home, third)).json()["state"] == "running"
                # Revoking the actor before the work is saved cancels it.
                await set_role(env, "actor", home, "viewer")
                assert await runner.jobs.cancel_unauthorized(claimed[0]) is True
            finally:
                await runner.aclose()
            revoked = (await status(env, home, third)).json()
            assert revoked["state"] == "cancelled" and revoked["outcome"] == "cancelled"
            assert await count(env, EvalRunOutput) == 0

    asyncio.run(exercise())


def test_actor_revoked_before_claim_is_cancelled_without_results(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home = env.projects["home"]
            dataset, revision = await make_revision(env, home, synthetic("a"))
            good = body(dataset, revision, {1: "a"})
            revoked = []
            for index in range(3):
                response = await submit(env, home, good, f"revoke-{index:05d}")
                assert response.status_code == 202
                revoked.append(response.json()["eval_run_id"])
            async with env.peer("second") as second:
                valid = await submit(
                    env, home, good, "valid-after", client=second, who="second"
                )
            assert valid.status_code == 202
            valid_id = valid.json()["eval_run_id"]
            await set_role(env, "actor", home, "viewer")
            assert await drain(env, home) == [UUID(run) for run in [*revoked, valid_id]]
            async with env.peer("admin") as admin:
                for run in revoked:
                    state = (await status(env, home, run, client=admin)).json()
                    assert state["state"] == "cancelled" and state["cases"] == []
                assert (await status(env, home, valid_id, client=admin)).json()[
                    "outcome"
                ] == "passed"
            assert await count(env, EvalResult) == 1
            assert await count(env, EvalRunOutput) == 0

    asyncio.run(exercise())


def test_interrupted_run_is_reclaimed_and_late_worker_is_fenced(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home = env.projects["home"]
            dataset, revision = await make_revision(
                env, home, synthetic("a"), synthetic("b")
            )
            good = body(dataset, revision, {1: "a", 2: "b"})
            run = (await submit(env, home, good, "interrupt-001")).json()["eval_run_id"]
            runner = EvalRunner(env.runtime, lease_seconds=0.5)
            try:
                lost = await runner.jobs.claim(
                    home, operation="evaluation"
                )  # a worker that then disappears
                assert lost is not None
                assert (await status(env, home, run)).json()["state"] == "running"
                await asyncio.sleep(0.8)
                assert await runner.run_next(home) == UUID(run)
                # The first worker returns late. Its lease was superseded.
                saved = []

                async def save(_):
                    saved.append(True)

                late = await runner.jobs.complete(
                    lost[0],
                    actual_units=0,
                    succeeded=True,
                    result_id=UUID(run),
                    save_result=save,
                )
                assert late is False and saved == []
            finally:
                await runner.aclose()
            done = (await status(env, home, run)).json()
            assert done["state"] == "completed" and done["outcome"] == "passed"
            assert await count(env, EvalResult) == 2
            assert await count(env, EvalSummary) == 1
            async with env.owner() as db:
                job = await db.scalar(sa.select(Job))
            assert job.lease_version == 2 and job.state == "succeeded"

    asyncio.run(exercise())


def test_infrastructure_errors_are_distinct_from_regressions(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home = env.projects["home"]
            dataset, revision = await make_revision(env, home, synthetic("a"))
            good = body(dataset, revision, {1: "a"})
            # Workers that keep losing the run exhaust its attempts.
            run = (await submit(env, home, good, "attempts-001")).json()["eval_run_id"]
            runner = EvalRunner(env.runtime, lease_seconds=0.3, max_attempts=2)
            try:
                for _ in range(2):
                    assert (
                        await runner.jobs.claim(home, operation="evaluation")
                        is not None
                    )
                    await asyncio.sleep(0.5)
            finally:
                await runner.aclose()
            # A normal lease, so a slow machine cannot lose this one too.
            runner = EvalRunner(env.runtime, max_attempts=2)
            try:
                assert await runner.run_next(home) == UUID(run)
            finally:
                await runner.aclose()
            failed = (await status(env, home, run)).json()
            assert failed["state"] == "error"
            assert failed["outcome"] == "infrastructure_error"
            assert failed["counts"] is None and failed["cases"] == []
            # An exhausted CPU allowance never produces a partial verdict.
            slow = await submit(env, home, good, "cpu-00000001")
            await drain(env, home, cpu_seconds=0)
            timed_out = (await status(env, home, slow.json()["eval_run_id"])).json()
            assert timed_out["outcome"] == "infrastructure_error"
            assert await count(env, EvalResult) == 0
            assert await count(env, EvalRunOutput) == 0

    asyncio.run(exercise())


def result_row(project, run_id, **overrides):
    return {
        "project_id": project,
        "run_id": run_id,
        "position": 1,
        "evaluator_index": 0,
        "kind": "exact_match",
        "version": 1,
        "status": "pass",
        "code": None,
    } | overrides


def test_runtime_role_cannot_rewrite_runs_and_summary_needs_every_result(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home = env.projects["home"]
            dataset, revision = await make_revision(
                env, home, synthetic("a"), synthetic("b")
            )
            done = await run_one(
                env, home, body(dataset, revision, {1: "a", 2: "b"}), "immutable-01"
            )
            run_id = UUID(done["eval_run_id"])

            async def refused(*statements, state="42501"):
                with pytest.raises(DBAPIError) as error:
                    async with env.runtime() as db, db.begin():
                        for statement in statements:
                            await db.execute(statement)
                assert error.value.orig.sqlstate == state, [str(s) for s in statements]

            for statement in (
                sa.update(EvalRun).values(label="renamed"),
                sa.update(EvalRun).values(min_pass_bp=0),
                sa.delete(EvalRun),
                sa.update(EvalResult).values(status="pass"),
                sa.delete(EvalResult),
                sa.update(EvalSummary).values(outcome="passed"),
                sa.delete(EvalSummary),
                sa.update(EvalRunOutput).values(output="changed"),
                sa.delete(EvalRunOutput),
                sa.text("TRUNCATE eval_results"),
            ):
                await refused(statement)
            # The publication transaction is server assigned.
            await refused(
                sa.text(
                    "INSERT INTO eval_runs (project_id, id, revision_id, case_count,"
                    " actor_id, label, engine_version, evaluators, evaluator_digest,"
                    " candidate_digest, min_pass_bp, max_regressions, publication_xid)"
                    " SELECT project_id, gen_random_uuid(), revision_id, case_count,"
                    " actor_id, label, engine_version, evaluators, evaluator_digest,"
                    " candidate_digest, min_pass_bp, max_regressions, 1"
                    " FROM eval_runs LIMIT 1"
                )
            )
            # Late rows cannot be added to a published or a summarized run.
            await refused(
                sa.insert(EvalRunOutput.__table__).values(
                    project_id=home, run_id=run_id, position=1, output="x"
                ),
                state="23514",
            )
            await refused(
                sa.insert(EvalResult.__table__).values(
                    result_row(home, run_id, evaluator_index=1)
                ),
                state="23514",
            )
            # A summary cannot commit without one result per case and evaluator.
            queued = await submit(
                env, home, body(dataset, revision, {1: "a"}), "incomplete-01"
            )
            partial = UUID(queued.json()["eval_run_id"])
            summary = {
                "project_id": home,
                "run_id": partial,
                "case_count": 2,
                "outcome": "passed",
                "pass_count": 1,
                "fail_count": 0,
                "error_count": 0,
                "skipped_count": 0,
                "regressed_count": 0,
                "reasons": [],
            }
            await refused(
                sa.insert(EvalResult.__table__).values(result_row(home, partial)),
                sa.insert(EvalSummary.__table__).values(summary),
                state="23514",
            )
            # A skipped result needs its reason, and an answered one carries none.
            await refused(
                sa.insert(EvalResult.__table__).values(
                    result_row(home, partial, status="skipped")
                ),
                state="23514",
            )
            await refused(
                sa.insert(EvalResult.__table__).values(
                    result_row(home, partial, code="tombstoned")
                ),
                state="23514",
            )
            for outside in ({"position": 3}, {"evaluator_index": 1}):
                await refused(
                    sa.insert(EvalResult.__table__).values(
                        result_row(home, partial, **outside)
                    ),
                    state="23514",
                )
            async with env.runtime.begin() as closing:
                await closing.execute(
                    sa.insert(EvalResult.__table__),
                    [result_row(home, partial, position=i) for i in (1, 2)],
                )
                await closing.execute(
                    sa.insert(EvalSummary.__table__).values(summary | {"pass_count": 2})
                )
                # The result insert must serialize with the uncommitted verdict.
                await refused(
                    sa.text("SET LOCAL lock_timeout = '100ms'"),
                    sa.insert(EvalResult.__table__).values(
                        result_row(home, partial, evaluator_index=1)
                    ),
                    state="55P03",
                )

    asyncio.run(exercise())


def test_autostarted_runner_settles_a_submitted_run(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(
            migrated_database, auth_settings(), peppers, autostart=True
        ) as env:
            home = env.projects["home"]
            dataset, revision = await make_revision(env, home, synthetic("a"))
            response = await submit(
                env, home, body(dataset, revision, {1: "a"}), "auto-0000001"
            )
            assert response.status_code == 202
            run = response.json()["eval_run_id"]
            for _ in range(100):
                state = (await status(env, home, run)).json()
                if state["state"] == "completed":
                    break
                await asyncio.sleep(0.1)
            assert state["outcome"] == "passed"
            await env.app.state.eval_runner.aclose()

    asyncio.run(exercise())


def run_cli(url, role, project, run_id, monkeypatch):
    def engine():
        return create_async_engine(
            url, connect_args={"server_settings": {"role": role}}, hide_parameters=True
        )

    monkeypatch.setattr(cli, "create_database_engine", engine)
    return cli.run_regress(
        argparse.Namespace(project_id=str(project), run_id=str(run_id))
    )


def test_offline_command_exit_statuses(
    migrated_database, auth_settings, peppers, monkeypatch, capsys
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home = env.projects["home"]
            dataset, revision = await make_revision(
                env, home, synthetic("a"), synthetic("b")
            )

            async def command(run_id):
                code = await asyncio.to_thread(
                    run_cli, env.url, env.role, home, run_id, monkeypatch
                )
                captured = capsys.readouterr()
                command.err = captured.err
                return code, (json.loads(captured.out) if captured.out else None)

            good = body(dataset, revision, {1: "a", 2: "b"})
            passing = (await submit(env, home, good, "cli-passing-1")).json()
            code, report = await command(passing["eval_run_id"])
            assert code == cli.PASSED == 0
            assert report["outcome"] == "passed" and report["exit_status"] == 0

            bad = body(
                dataset,
                revision,
                {1: "a", 2: "WRONG"},
                baseline_run_id=passing["eval_run_id"],
            )
            regress = (await submit(env, home, bad, "cli-regress-1")).json()
            code, report = await command(regress["eval_run_id"])
            assert code == cli.REGRESSED == 10
            assert report["outcome"] == "regressed"
            assert report["counts"]["regressed"] == 1
            assert report["baseline_run_id"] == passing["eval_run_id"]
            assert report["baseline_thresholds"] == passing["thresholds"]

            # Running a settled run again is stable and runs nothing.
            code, again = await command(regress["eval_run_id"])
            assert code == 10 and again == report

            lax = await run_one(
                env,
                home,
                bad | {"baseline_run_id": None, "thresholds": {"min_pass_bp": 0}},
                "cli-lax-base",
            )
            assert lax["outcome"] == "passed" and lax["counts"]["fail"] == 1
            compared = (
                await submit(
                    env,
                    home,
                    bad
                    | {
                        "baseline_run_id": lax["eval_run_id"],
                        "thresholds": {"min_pass_bp": 0},
                    },
                    "cli-lax-compare",
                )
            ).json()
            assert compared["baseline_run_id"] == lax["eval_run_id"]
            assert compared["baseline_thresholds"] == lax["thresholds"]
            assert compared["baseline_failed_cases"] == 1
            code, report = await command(compared["eval_run_id"])
            assert code == cli.PASSED
            assert report["counts"]["regressed"] == 0
            assert report["baseline_run_id"] == compared["baseline_run_id"]
            assert report["baseline_thresholds"] == compared["baseline_thresholds"]
            assert report["baseline_failed_cases"] == 1

            cancelled = (await submit(env, home, good, "cli-cancel-01")).json()
            stop = await env.client.post(
                f"{ROOT}/{cancelled['eval_run_id']}/cancel",
                params=scope(home),
                headers=headers(),
            )
            assert stop.status_code == 200
            code, report = await command(cancelled["eval_run_id"])
            assert code == cli.CANCELLED == 30
            assert report["outcome"] == "cancelled"

            def boom(*args, **kwargs):
                raise RuntimeError("synthetic scoring failure with private detail")

            with monkeypatch.context() as patch:
                patch.setattr(runner_module, "evaluate_cases", boom)
                broken = (await submit(env, home, good, "cli-broken-01")).json()
                code, report = await command(broken["eval_run_id"])
            assert code == cli.INFRASTRUCTURE_ERROR == 20
            assert report["outcome"] == "infrastructure_error"
            assert "private detail" not in json.dumps(report)

            # Another worker holds a live lease: the command reports it as pending.
            held = (await submit(env, home, good, "cli-pending-1")).json()
            holder = EvalRunner(env.runtime, lease_seconds=60)
            try:
                assert await holder.jobs.claim(home, operation="evaluation") is not None
                code, report = await command(held["eval_run_id"])
            finally:
                await holder.aclose()
            assert code == cli.PENDING == 40
            assert report["state"] == "running" and report["outcome"] is None

            # An unknown run and a malformed ID are usage failures, not outcomes.
            code, _ = await command(uuid4())
            assert code == 1
            assert "No such run" in command.err
            malformed = await asyncio.to_thread(
                cli.run_regress,
                argparse.Namespace(project_id="nope", run_id=str(uuid4())),
            )
            assert malformed == 1

    asyncio.run(exercise())


async def run_list(env, project, *, client=None, **params):
    return await (client or env.client).get(ROOT, params=scope(project) | params)


def test_run_list_pages_newest_first_with_stored_verdicts(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home, other = env.projects["home"], env.projects["other"]
            empty = await run_list(env, home)
            assert empty.status_code == 200, empty.text
            assert empty.json() == {"runs": [], "next_cursor": None}

            dataset, revision = await make_revision(env, home, synthetic("a"))
            payload = body(dataset, revision, {1: "a"})
            done = await run_one(env, home, payload, "list-done")
            cancelled = await submit(env, home, payload, "list-cancelled")
            cancelled_id = cancelled.json()["eval_run_id"]
            response = await env.client.post(
                f"{ROOT}/{cancelled_id}/cancel",
                params=scope(home),
                headers=headers(),
            )
            assert response.status_code == 200, response.text
            queued = await submit(env, home, payload, "list-queued")
            queued_id = queued.json()["eval_run_id"]
            foreign_dataset, foreign_revision = await make_revision(
                env, other, synthetic("a")
            )
            foreign = await submit(
                env,
                other,
                body(foreign_dataset, foreign_revision, {1: "a"}),
                "list-other",
            )
            assert foreign.status_code == 202, foreign.text

            full = (await run_list(env, home)).json()
            assert full["next_cursor"] is None
            rows = full["runs"]
            assert [row["eval_run_id"] for row in rows] == [
                queued_id,
                cancelled_id,
                done["eval_run_id"],
            ]
            assert [(row["state"], row["outcome"]) for row in rows] == [
                ("queued", None),
                ("cancelled", "cancelled"),
                ("completed", "passed"),
            ]
            assert [row["counts"] for row in rows] == [None, None, done["counts"]]
            # Each row repeats the fields of the run itself, and nothing else.
            shared = {
                "eval_run_id",
                "dataset_id",
                "revision_id",
                "label",
                "created_at",
                "state",
                "outcome",
                "expected_cases",
                "counts",
                "baseline_run_id",
            }
            assert all(set(row) == shared for row in rows)
            assert rows[2] == {key: done[key] for key in shared}

            seen, cursor = [], {}
            for _ in range(3):
                page = (await run_list(env, home, limit=1, **cursor)).json()
                seen += page["runs"]
                cursor = {"cursor": page["next_cursor"]}
            assert seen == rows
            assert cursor == {"cursor": None}

            token = (await run_list(env, home, limit=1)).json()["next_cursor"]
            tampered = token[:-2] + ("AA" if token[-2:] != "AA" else "BB")
            for project, params in (
                (home, {"cursor": tampered}),
                (other, {"cursor": token}),
                (home, {"limit": "0"}),
                (home, {"limit": "101"}),
                (home, {"after": "1"}),
                (home, {"limit": ["1", "2"]}),
            ):
                refused = await run_list(env, project, **params)
                assert refused.status_code == 400, params
                assert refused.json()["code"] == "malformed_json"

            viewed = await run_list(env, env.projects["viewer"])
            assert viewed.status_code == 200
            assert viewed.json()["runs"] == []
            for project in (env.projects["foreign"], uuid4()):
                refused = await run_list(env, project)
                assert (refused.status_code, refused.json()["code"]) == (
                    404,
                    "forbidden",
                )
            env.client.cookies.clear()
            assert (await run_list(env, home)).status_code == 401

    asyncio.run(exercise())


@pytest.mark.parametrize("hidden_by", ["expiry", "deletion"])
def test_run_list_hides_what_the_run_read_hides(
    migrated_database, auth_settings, peppers, hidden_by
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home = env.projects["home"]
            case = await capture_case(env, home)
            dataset, revision = await make_revision(env, home, case)
            hidden = await run_one(
                env,
                home,
                body(dataset, revision, {1: "captured answer"}),
                "list-hidden",
            )
            kept_dataset, kept_revision = await make_revision(env, home, synthetic("a"))
            async with env.owner.begin() as db:
                if hidden_by == "expiry":
                    await db.execute(
                        sa.update(Project)
                        .where(Project.id == home)
                        .values(
                            dataset_before=sa.select(DatasetRevision.created_at)
                            .where(DatasetRevision.id == UUID(kept_revision))
                            .scalar_subquery()
                        )
                    )
                else:
                    db.add(
                        TraceDeletion(
                            project_id=home,
                            trace_id=UUID(case["source_trace_id"]),
                            actor_id=env.ids["admin"],
                            reason="request",
                        )
                    )
            kept = await run_one(
                env, home, body(kept_dataset, kept_revision, {1: "a"}), "list-kept"
            )

            read = await status(env, home, hidden["eval_run_id"])
            assert read.status_code == 404
            rows = (await run_list(env, home)).json()["runs"]
            assert [row["eval_run_id"] for row in rows] == [kept["eval_run_id"]]

    asyncio.run(exercise())
