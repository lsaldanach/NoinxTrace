"""Owner-only provider policy against the migrated schema and Compose grants."""

import asyncio
import runpy
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError

from app import pricing, project_policy
from app.api.v1.paid import price_active
from app.db.models import Price, Project, ProjectJobBudget
from app.db.session import create_database_engine, create_session_factory
from app.ingest.search_text import lock_search_project, set_search_enabled
from app.project_policy import ProjectPolicyError, set_budget, set_judge, set_replay
from app.provider_gateway import OPENAI_PROVIDER, OpenAIGateway

MODEL = "fixture-model"
START = datetime(2020, 1, 2, tzinfo=UTC)
INPUT_RATE = Decimal("0.012")
OUTPUT_RATE = Decimal("0.034")


@asynccontextmanager
async def owner_sessions():
    engine = create_database_engine()
    try:
        yield create_session_factory(engine)
    finally:
        await engine.dispose()


@asynccontextmanager
async def projects():
    async with owner_sessions() as sessions:
        project, other = uuid4(), uuid4()
        async with sessions.begin() as db:
            db.add_all(
                [
                    Project(id=project, name="Fixture\x1b\n\tname"),
                    Project(id=other, name="Other"),
                ]
            )
        yield sessions, project, other


def test_policy_prerequisites_activation_and_shutdown(migrated_database):
    async def exercise():
        async with projects() as (sessions, project, other):
            with pytest.raises(ProjectPolicyError, match="text search"):
                async with sessions.begin() as db:
                    await set_replay(db, project, True)
            assert await set_search_enabled(sessions, project, True)
            for operation, value in ((set_replay, True), (set_judge, "fixture-model")):
                with pytest.raises(ProjectPolicyError, match="set-budget"):
                    async with sessions.begin() as db:
                        await operation(db, project, value)

            async with sessions.begin() as db:
                await set_budget(db, project, 500)
                await set_replay(db, project, True)
                await set_judge(db, project, "fixture-model")
            async with sessions.begin() as db:
                lines = await project_policy.list_projects(db)
                assert (
                    f"{project}\tFixture   name\ton\toff\ton\tfixture-model\tUSD 500 / 0 / 0"
                    in lines
                )
                assert f"{other}\tOther\toff\toff\toff\toff\tunset" in lines

            assert await set_search_enabled(sessions, project, False)
            async with sessions.begin() as db:
                await db.execute(
                    sa.delete(ProjectJobBudget).where(
                        ProjectJobBudget.project_id == project
                    )
                )
                await set_replay(db, project, False)
                await set_judge(db, project, None)
            async with sessions.begin() as db:
                row = await db.get(Project, project)
                assert not row.replay_enabled
                assert row.judge_model is None

    asyncio.run(exercise())


def test_raising_a_budget_in_use_needs_confirmation(migrated_database):
    async def exercise():
        async with projects() as (sessions, project, _):
            async with sessions.begin() as db:
                await set_budget(db, project, 50)
                await set_budget(db, project, 60)
                await set_judge(db, project, "fixture-model")
            with pytest.raises(ProjectPolicyError, match="from 60 to 600 .*--apply"):
                async with sessions.begin() as db:
                    await set_budget(db, project, 600)
            async with sessions.begin() as db:
                assert (await db.get(ProjectJobBudget, project)).limit_units == 60
                await set_budget(db, project, 40)
                await set_budget(db, project, 600, confirmed=True)
            async with sessions.begin() as db:
                assert (await db.get(ProjectJobBudget, project)).limit_units == 600

    asyncio.run(exercise())


@pytest.mark.parametrize("encryption_state", ["activating", "active"])
def test_replay_refuses_encryption_but_manual_judge_does_not_require_search(
    migrated_database, encryption_state
):
    async def exercise():
        async with projects() as (sessions, project, _):
            async with sessions.begin() as db:
                row = await db.get(Project, project)
                row.encryption_state = encryption_state
                row.encryption_key_id = uuid4()
                await set_budget(db, project, 50)
            with pytest.raises(ProjectPolicyError, match="encrypted"):
                async with sessions.begin() as db:
                    await set_replay(db, project, True)
            async with sessions.begin() as db:
                await set_judge(db, project, "fixture-model")
            async with sessions.begin() as db:
                row = await db.get(Project, project)
                assert row.judge_model == "fixture-model"
                assert not row.replay_enabled

    asyncio.run(exercise())


def test_budget_preserves_counters_and_refuses_currency_conversion(migrated_database):
    async def exercise():
        async with projects() as (sessions, project, other):
            async with sessions.begin() as db:
                await set_budget(db, project, 100)
                db.add(
                    ProjectJobBudget(project_id=other, currency="EUR", limit_units=100)
                )
            async with sessions.begin() as db:
                budget = await db.get(ProjectJobBudget, project)
                budget.held_units, budget.spent_units = 25, 35
            with pytest.raises(ProjectPolicyError, match="reserved plus spent"):
                async with sessions.begin() as db:
                    await set_budget(db, project, 59)
            with pytest.raises(ProjectPolicyError, match="currency"):
                async with sessions.begin() as db:
                    await set_budget(db, other, 500)
            async with sessions.begin() as db:
                budget = await db.get(ProjectJobBudget, project)
                assert budget.limit_units == 100
                await set_budget(db, project, 60)
            async with sessions.begin() as db:
                budget = await db.get(ProjectJobBudget, project)
                assert (
                    budget.currency,
                    budget.limit_units,
                    budget.held_units,
                    budget.spent_units,
                ) == ("USD", 60, 25, 35)
                legacy = await db.get(ProjectJobBudget, other)
                assert (legacy.currency, legacy.limit_units) == ("EUR", 100)

    asyncio.run(exercise())


def test_unknown_project_and_shared_dispatch_lock(migrated_database):
    async def exercise():
        async with projects() as (sessions, project, _):
            missing = uuid4()
            for operation, value in (
                (set_budget, 0),
                (set_replay, False),
                (set_judge, None),
            ):
                with pytest.raises(ProjectPolicyError, match="No such project"):
                    async with sessions.begin() as db:
                        await operation(db, missing, value)
            async with sessions.begin() as dispatch:
                await lock_search_project(dispatch, project, shared=True)
                for operation, value in ((set_replay, False), (set_judge, None)):
                    with pytest.raises(DBAPIError) as refused:
                        async with sessions.begin() as db:
                            await db.execute(
                                sa.text("SET LOCAL lock_timeout = '100ms'")
                            )
                            await operation(db, project, value)
                    assert refused.value.orig.sqlstate == "55P03"

    asyncio.run(exercise())


def test_compose_runtime_cannot_change_provider_policy(migrated_database):
    async def exercise():
        role = f"fixture_runtime_{uuid4().hex}"
        grants = runpy.run_path(
            str(Path(__file__).resolve().parents[2] / "container-migrate.py")
        )["GRANTS"]
        async with projects() as (sessions, project, other):
            assert await set_search_enabled(sessions, project, True)
            async with sessions.begin() as db:
                await db.execute(sa.text(f"CREATE ROLE {role} NOLOGIN"))
                connection = await db.connection()
                for grant in grants:
                    await connection.exec_driver_sql(
                        grant.replace("noinxtrace_runtime", role)
                    )
                await set_budget(db, project, 100)
                await pricing.set_price(
                    db, OPENAI_PROVIDER, MODEL, INPUT_RATE, OUTPUT_RATE, START
                )
            try:
                async with sessions.begin() as db:
                    await db.execute(sa.text(f"SET LOCAL ROLE {role}"))
                    assert len(await project_policy.list_projects(db)) == 3
                for operation, target, value in (
                    (set_budget, project, 200),
                    (set_budget, other, 0),
                    (set_replay, project, True),
                    (set_judge, project, "fixture-model"),
                ):
                    with pytest.raises(DBAPIError) as refused:
                        async with sessions.begin() as db:
                            await db.execute(sa.text(f"SET LOCAL ROLE {role}"))
                            await operation(db, target, value)
                    assert refused.value.orig.sqlstate == "42501"
                for model in (MODEL, "fixture-new-model"):
                    with pytest.raises(DBAPIError) as refused:
                        async with sessions.begin() as db:
                            await db.execute(sa.text(f"SET LOCAL ROLE {role}"))
                            await pricing.set_price(
                                db, OPENAI_PROVIDER, model, INPUT_RATE, OUTPUT_RATE
                            )
                    assert refused.value.orig.sqlstate == "42501"
            finally:
                async with sessions.begin() as db:
                    await db.execute(sa.text(f"DROP OWNED BY {role}"))
                    await db.execute(sa.text(f"DROP ROLE {role}"))

    asyncio.run(exercise())


def test_new_usd_price_is_found_by_the_replay_lookup(migrated_database):
    async def exercise():
        async with owner_sessions() as sessions:
            async with sessions.begin() as db:
                before = await db.scalar(sa.select(sa.func.clock_timestamp()))
                created = await pricing.set_price(
                    db, OPENAI_PROVIDER, MODEL, INPUT_RATE, OUTPUT_RATE
                )
            gateway = OpenAIGateway(frozenset({MODEL}), "SyntheticFixtureKey" * 2)
            route = gateway.route(OPENAI_PROVIDER, MODEL)
            assert route is not None
            async with sessions.begin() as db:
                now = await db.scalar(sa.select(sa.func.clock_timestamp()))
                price = await pricing.latest_price(db, route.provider, route.model, now)
                assert price.id == created.id
                assert before <= price.effective_from <= now
                assert price.effective_until is None
                assert price.currency == "USD"
                assert (price.input_per_million, price.output_per_million) == (
                    INPUT_RATE,
                    OUTPUT_RATE,
                )
                assert await db.scalar(sa.select(price_active(route, price))) is True
                assert pricing.estimate(100, 100, now, price) == (
                    "estimated",
                    price.id,
                    Decimal("0.0000046"),
                )

    asyncio.run(exercise())


def test_repricing_closes_only_the_previous_open_interval(migrated_database):
    async def exercise():
        change = START + timedelta(days=1)
        async with owner_sessions() as sessions:
            async with sessions.begin() as db:
                first = await pricing.set_price(
                    db, OPENAI_PROVIDER, MODEL, INPUT_RATE, OUTPUT_RATE, START
                )
                other = await pricing.set_price(
                    db, "FixtureProvider", MODEL, INPUT_RATE, OUTPUT_RATE, START
                )
            async with sessions.begin() as db:
                second = await pricing.set_price(
                    db, OPENAI_PROVIDER, MODEL, OUTPUT_RATE, INPUT_RATE, change
                )
            async with sessions.begin() as db:
                rows = {row.id: row for row in await pricing.list_prices(db)}
                assert (rows[first.id].version, rows[first.id].effective_from) == (
                    first.version,
                    START,
                )
                assert (
                    rows[first.id].input_per_million,
                    rows[first.id].output_per_million,
                ) == (INPUT_RATE, OUTPUT_RATE)
                assert (
                    rows[first.id].effective_until
                    == rows[second.id].effective_from
                    == change
                )
                assert rows[second.id].effective_until is None
                assert rows[second.id].version != first.version
                assert (
                    rows[second.id].input_per_million,
                    rows[second.id].output_per_million,
                ) == (OUTPUT_RATE, INPUT_RATE)
                assert rows[other.id].effective_until is None
                assert (
                    await pricing.latest_price(db, OPENAI_PROVIDER, MODEL, START)
                ).id == first.id
                assert (
                    await pricing.latest_price(db, OPENAI_PROVIDER, MODEL, change)
                ).id == second.id
                assert (
                    await pricing.latest_price(db, "fixtureprovider", MODEL, change)
                    is None
                )

    asyncio.run(exercise())


def test_price_schedule_rejects_older_equal_and_overlapping_starts(migrated_database):
    async def exercise():
        latest = START + timedelta(days=1)
        proposed = START + timedelta(days=2)
        end = START + timedelta(days=3)
        async with owner_sessions() as sessions:
            async with sessions.begin() as db:
                first = await pricing.set_price(
                    db, OPENAI_PROVIDER, MODEL, INPUT_RATE, OUTPUT_RATE, START
                )
                # Simulate an imported schedule with a closed older interval.
                first.effective_until = end
                db.add(
                    Price(
                        id=uuid4(),
                        provider=OPENAI_PROVIDER,
                        model=MODEL,
                        version="legacy",
                        currency="USD",
                        input_per_million=OUTPUT_RATE,
                        output_per_million=INPUT_RATE,
                        effective_from=latest,
                        effective_until=proposed,
                    )
                )
            for at, reason in (
                (START, "later than the latest"),
                (latest, "later than the latest"),
                (proposed, "overlaps an existing"),
            ):
                with pytest.raises(pricing.PriceScheduleError, match=reason):
                    async with sessions.begin() as db:
                        await pricing.set_price(
                            db, OPENAI_PROVIDER, MODEL, INPUT_RATE, OUTPUT_RATE, at
                        )
            async with sessions.begin() as db:
                older, newest = await pricing.list_prices(db)
                assert older.effective_until == end
                assert newest.effective_until == proposed
                # Older rate is still in its interval, but an expired newer
                # version leaves a gap under the production selection rule.
                matched = await pricing.latest_price(
                    db, OPENAI_PROVIDER, MODEL, proposed
                )
                assert matched.id == newest.id
                assert pricing.estimate(1, 1, proposed, matched) == (
                    "missing_price",
                    None,
                    None,
                )

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "fixed_time", [True, False], ids=["same-start", "database-clock"]
)
def test_simultaneous_price_registrations_serialize(migrated_database, fixed_time):
    async def exercise():
        async with owner_sessions() as sessions:
            async with sessions.begin() as db:
                first = await pricing.set_price(
                    db, OPENAI_PROVIDER, MODEL, INPUT_RATE, OUTPUT_RATE, START
                )
            change = START + timedelta(days=1) if fixed_time else None

            async def register(rate):
                async with sessions.begin() as db:
                    return await pricing.set_price(
                        db, OPENAI_PROVIDER, MODEL, rate, OUTPUT_RATE, change
                    )

            results = await asyncio.gather(
                register(INPUT_RATE), register(OUTPUT_RATE), return_exceptions=True
            )
            created = [row for row in results if isinstance(row, Price)]
            refused = [
                error
                for error in results
                if isinstance(error, pricing.PriceScheduleError)
            ]
            if fixed_time:
                assert len(created) == len(refused) == 1, results
                assert "later than the latest" in str(refused[0])
                assert created[0].effective_from == change
            else:
                assert len(created) == 2, results
            async with sessions.begin() as db:
                schedule = await pricing.list_prices(db)
                assert schedule[0].id == first.id
                assert {row.id for row in schedule[1:]} == {row.id for row in created}
                for older, newer in pairwise(schedule):
                    assert older.effective_from < newer.effective_from
                    assert older.effective_until == newer.effective_from
                assert schedule[-1].effective_until is None

    asyncio.run(exercise())
