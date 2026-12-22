import asyncio
import shutil
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy.exc import DBAPIError

from app.db.models import Project, Span, Trace

STARTED_AT = datetime(2025, 1, 1, tzinfo=UTC)
BASELINE = "0001_baseline"
INGEST_KEYS = "0002_ingest_keys"
HEAD = "0014_encryption"
RETENTION = "0012_retention"
EVAL_RUNS = "0010_eval_runs"
RETENTION_TABLES = {"trace_deletions", "deleted_spans", "retention_events"}
REPLAY = "0009_replay"
DATASETS = "0008_datasets"
BASELINE_TABLES = {"projects", "traces", "spans"}
INGEST_KEY_TABLES = BASELINE_TABLES | {"ingest_keys"}
TABLES = (
    INGEST_KEY_TABLES
    | RETENTION_TABLES
    | {
        "principals",
        "memberships",
        "sessions",
        "auth_throttles",
        "project_job_budgets",
        "jobs",
        "prices",
        "usage_estimates",
        "span_search_text",
        "datasets",
        "dataset_revisions",
        "dataset_cases",
        "dataset_capture_content",
        "replay_results",
        "eval_runs",
        "eval_run_outputs",
        "eval_results",
        "eval_summaries",
        "ingest_quota_buckets",
        "eval_judgements",
        "project_keys",
    }
)

CONSTRAINTS = sa.text("""
    SELECT conname, pg_get_constraintdef(pg_constraint.oid)
    FROM pg_constraint
    JOIN pg_class ON pg_class.oid = conrelid
    JOIN pg_namespace ON pg_namespace.oid = relnamespace
    WHERE nspname = 'public' AND relname IN ('projects', 'traces', 'spans')
""")
INDEXES = sa.text("""
    SELECT indexname, indexdef FROM pg_indexes
    WHERE schemaname = 'public' AND tablename IN ('projects', 'traces', 'spans')
""")
ALL_CONSTRAINTS = sa.text("""
    SELECT conname, pg_get_constraintdef(pg_constraint.oid)
    FROM pg_constraint
    JOIN pg_class ON pg_class.oid = conrelid
    JOIN pg_namespace ON pg_namespace.oid = relnamespace
    WHERE nspname = 'public'
""")
ALL_INDEXES = sa.text("""
    SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'public'
""")


async def seed_trace(connection, project_id, trace_id):
    await connection.execute(
        sa.insert(Project).values(id=project_id, name="Synthetic project")
    )
    await connection.execute(
        sa.insert(Trace).values(
            project_id=project_id, trace_id=trace_id, started_at=STARTED_AT
        )
    )


def span_insert(project_id, trace_id, **overrides):
    values = {
        "project_id": project_id,
        "trace_id": trace_id,
        "span_id": uuid4(),
        "name": "synthetic operation",
        "kind": "agent",
        "status": "success",
        "started_at": STARTED_AT,
        "duration_ns": 0,
        "capture_policy_version": 1,
    }
    return sa.insert(Span).values(values | overrides)


async def assert_rejected(connection, statement, sqlstate, constraint=None):
    with pytest.raises(DBAPIError) as rejected:
        async with connection.begin_nested():
            await connection.execute(statement)
    assert rejected.value.orig.sqlstate == sqlstate
    if constraint:
        assert rejected.value.orig.__cause__.constraint_name == constraint


def test_catalog_and_time_lookup(migrated_database, db_connect):
    async def exercise():
        async with db_connect(migrated_database) as connection:
            constraints = dict((await connection.execute(CONSTRAINTS)).tuples().all())
            assert constraints["pk_projects"] == "PRIMARY KEY (id)"
            assert constraints["pk_traces"] == "PRIMARY KEY (project_id, trace_id)"
            assert constraints["pk_spans"] == "PRIMARY KEY (project_id, span_id)"
            assert (
                constraints["uq_spans_project_id_span_id"]
                == "UNIQUE (project_id, span_id)"
            )
            assert constraints["fk_traces_project_id_projects"] == (
                "FOREIGN KEY (project_id) REFERENCES projects(id)"
            )
            span_foreign_keys = {
                name for name in constraints if name.startswith("fk_spans_")
            }
            assert span_foreign_keys == {
                "fk_spans_project_id_trace_id_traces",
                "fk_spans_project_id_input_key_id_project_keys",
                "fk_spans_project_id_output_key_id_project_keys",
            }
            assert constraints["fk_spans_project_id_trace_id_traces"] == (
                "FOREIGN KEY (project_id, trace_id) REFERENCES traces(project_id, trace_id)"
            )

            indexes = dict((await connection.execute(INDEXES)).tuples().all())
            expected_columns = {
                "pk_projects": "id",
                "pk_traces": "project_id, trace_id",
                "pk_spans": "project_id, span_id",
                "uq_spans_project_id_span_id": "project_id, span_id",
                "ix_spans_project_time": "project_id, started_at DESC, span_id DESC",
                "ix_spans_project_trace_time": "project_id, trace_id, started_at, span_id",
                "ix_spans_project_trace_parent": "project_id, trace_id, parent_span_id",
                "ix_traces_project_time": "project_id, started_at DESC, trace_id DESC",
            }
            assert set(indexes) == set(expected_columns)
            for index, columns in expected_columns.items():
                assert indexes[index].endswith(f"USING btree ({columns})")

            project_id, trace_id = uuid4(), uuid4()
            await seed_trace(connection, project_id, trace_id)
            for offset in range(64):
                await connection.execute(
                    span_insert(
                        project_id,
                        trace_id,
                        started_at=STARTED_AT + timedelta(seconds=offset),
                    )
                )
            await connection.execute(sa.text("ANALYZE spans"))
            await connection.execute(sa.text("SET LOCAL enable_seqscan = off"))
            plan = await connection.execute(
                sa.text("""
                    EXPLAIN SELECT span_id FROM spans
                    WHERE project_id = :project_id ORDER BY started_at DESC LIMIT 50
                """),
                {"project_id": project_id},
            )
            assert any("ix_spans_project_time" in line for line in plan.scalars())
            sizes = await connection.execute(
                sa.text("""
                    SELECT indexname, pg_relation_size((schemaname || '.' || indexname)::regclass)
                    FROM pg_indexes
                    WHERE schemaname = 'public' AND tablename IN ('projects', 'traces', 'spans')
                    ORDER BY indexname
                """)
            )
            print(
                f"Index sizes in bytes after 64 synthetic spans: {dict(sizes.tuples().all())}"
            )

    asyncio.run(exercise())


def public_tables(url, db_connect):
    async def read():
        async with db_connect(url) as connection:
            return set(
                await connection.scalars(
                    sa.text(
                        "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                    )
                )
            )

    return asyncio.run(read())


def schema_snapshot(url, db_connect):
    async def read():
        async with db_connect(url) as connection:
            return (
                dict((await connection.execute(ALL_CONSTRAINTS)).tuples().all()),
                dict((await connection.execute(ALL_INDEXES)).tuples().all()),
            )

    return asyncio.run(read())


def test_baseline_revision_creates_exactly_the_baseline_tables(
    fresh_database, db_connect, alembic_config
):
    assert public_tables(fresh_database, db_connect) == set()
    command.upgrade(alembic_config, BASELINE)
    assert public_tables(fresh_database, db_connect) == BASELINE_TABLES | {
        "alembic_version"
    }
    alembic_config.stdout = StringIO()
    command.current(alembic_config)
    current = alembic_config.stdout.getvalue().strip()
    assert current.startswith(BASELINE)
    assert "(head)" not in current


def test_head_adds_ingest_keys_and_round_trips(
    fresh_database, db_connect, alembic_config
):
    assert ScriptDirectory.from_config(alembic_config).get_heads() == [HEAD]
    command.upgrade(alembic_config, BASELINE)
    baseline_snapshot = schema_snapshot(fresh_database, db_connect)
    command.upgrade(alembic_config, "head")
    assert public_tables(fresh_database, db_connect) == TABLES | {"alembic_version"}

    alembic_config.stdout = StringIO()
    command.current(alembic_config)
    assert alembic_config.stdout.getvalue().strip() == f"{HEAD} (head)"
    command.check(alembic_config)
    assert "No new upgrade operations detected" in alembic_config.stdout.getvalue()

    command.downgrade(alembic_config, BASELINE)
    assert public_tables(fresh_database, db_connect) == BASELINE_TABLES | {
        "alembic_version"
    }
    assert schema_snapshot(fresh_database, db_connect) == baseline_snapshot
    command.upgrade(alembic_config, "head")

    original = schema_snapshot(fresh_database, db_connect)
    command.downgrade(alembic_config, "base")
    assert public_tables(fresh_database, db_connect) == {"alembic_version"}
    command.upgrade(alembic_config, "head")
    assert schema_snapshot(fresh_database, db_connect) == original
    command.check(alembic_config)


def test_sessions_revision_round_trips_over_ingest_keys(
    fresh_database, db_connect, alembic_config
):
    command.upgrade(alembic_config, INGEST_KEYS)
    before = schema_snapshot(fresh_database, db_connect)
    assert public_tables(fresh_database, db_connect) == INGEST_KEY_TABLES | {
        "alembic_version"
    }
    command.upgrade(alembic_config, "head")
    assert public_tables(fresh_database, db_connect) == TABLES | {"alembic_version"}
    command.downgrade(alembic_config, INGEST_KEYS)
    assert schema_snapshot(fresh_database, db_connect) == before
    command.upgrade(alembic_config, "head")
    command.check(alembic_config)


def test_replay_round_trip_preserves_projects_and_datasets(
    fresh_database, alembic_config, db_connect
):
    async def project_flag():
        async with db_connect(fresh_database) as connection:
            assert (
                await connection.exec_driver_sql("SELECT name FROM datasets")
            ).scalar_one() == "Synthetic cases"
            return (
                await connection.exec_driver_sql("SELECT replay_enabled FROM projects")
            ).scalar_one()

    async def seed():
        async with db_connect(fresh_database) as connection, connection.begin():
            project = uuid4()
            await connection.execute(
                sa.insert(Project).values(id=project, name="Synthetic project")
            )
            await connection.execute(
                sa.text(
                    "INSERT INTO datasets (id, project_id, name) VALUES (:id, :project, 'Synthetic cases')"
                ),
                {"id": uuid4(), "project": project},
            )

    command.upgrade(alembic_config, DATASETS)
    asyncio.run(seed())
    before = public_tables(fresh_database, db_connect)
    command.upgrade(alembic_config, REPLAY)
    assert asyncio.run(project_flag()) is False
    assert public_tables(fresh_database, db_connect) == before | {"replay_results"}
    command.downgrade(alembic_config, DATASETS)
    assert public_tables(fresh_database, db_connect) == before
    command.upgrade(alembic_config, REPLAY)
    assert asyncio.run(project_flag()) is False


def test_eval_runs_round_trip_preserves_jobs_and_datasets(
    fresh_database, alembic_config, db_connect
):
    async def seed():
        async with db_connect(fresh_database) as connection, connection.begin():
            project = uuid4()
            await connection.execute(
                sa.insert(Project).values(id=project, name="Synthetic project")
            )
            await connection.execute(
                sa.text(
                    "INSERT INTO datasets (id, project_id, name) VALUES (:id, :project, 'Synthetic cases')"
                ),
                {"id": uuid4(), "project": project},
            )

    async def datasets():
        async with db_connect(fresh_database) as connection:
            return (
                await connection.exec_driver_sql("SELECT count(*) FROM datasets")
            ).scalar_one()

    command.upgrade(alembic_config, REPLAY)
    asyncio.run(seed())
    before = public_tables(fresh_database, db_connect)
    command.upgrade(alembic_config, EVAL_RUNS)
    assert public_tables(fresh_database, db_connect) == before | {
        "eval_runs",
        "eval_run_outputs",
        "eval_results",
        "eval_summaries",
    }
    assert asyncio.run(datasets()) == 1
    command.downgrade(alembic_config, REPLAY)
    assert public_tables(fresh_database, db_connect) == before
    command.upgrade(alembic_config, EVAL_RUNS)
    command.upgrade(alembic_config, HEAD)
    command.check(alembic_config)


def test_judge_upgrade_leaves_existing_projects_off(
    fresh_database, alembic_config, db_connect
):
    async def seed():
        async with db_connect(fresh_database) as connection, connection.begin():
            await connection.execute(
                sa.insert(Project).values(id=uuid4(), name="Synthetic project")
            )

    async def judge_model():
        async with db_connect(fresh_database) as connection:
            return (
                await connection.exec_driver_sql("SELECT judge_model FROM projects")
            ).scalar_one()

    command.upgrade(alembic_config, RETENTION)
    asyncio.run(seed())
    before = public_tables(fresh_database, db_connect)
    command.upgrade(alembic_config, HEAD)
    assert asyncio.run(judge_model()) is None
    assert public_tables(fresh_database, db_connect) == before | {
        "eval_judgements",
        "project_keys",
    }
    command.downgrade(alembic_config, RETENTION)
    assert public_tables(fresh_database, db_connect) == before
    command.upgrade(alembic_config, HEAD)
    command.check(alembic_config)


def test_failed_migration_rolls_back(
    fresh_database, db_connect, alembic_config, tmp_path
):
    original_location = alembic_config.get_main_option("script_location")
    copied_migrations = tmp_path / "migrations"
    shutil.copytree(
        original_location,
        copied_migrations,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    revision = Path(copied_migrations, "versions", f"{BASELINE}.py")
    original = revision.read_text(encoding="utf-8")
    revision.write_text(
        original.replace(
            "\n\ndef downgrade()",
            '\n    op.execute("SELECT 1 / 0")\n\n\ndef downgrade()',
        ),
        encoding="utf-8",
    )
    alembic_config.set_main_option(
        "script_location", str(copied_migrations).replace("%", "%%")
    )
    with pytest.raises(DBAPIError) as failed:
        command.upgrade(alembic_config, "head")
    assert failed.value.orig.sqlstate == "22012"
    assert public_tables(fresh_database, db_connect) == set()

    alembic_config.set_main_option(
        "script_location", original_location.replace("%", "%%")
    )
    command.upgrade(alembic_config, "head")
    recovered = schema_snapshot(fresh_database, db_connect)
    assert public_tables(fresh_database, db_connect) == TABLES | {"alembic_version"}
    command.upgrade(alembic_config, "head")
    assert schema_snapshot(fresh_database, db_connect) == recovered
    command.check(alembic_config)


def test_runtime_grants(migrated_database, db_connect):
    async def exercise():
        async with db_connect(migrated_database) as connection:
            project_id, trace_id = uuid4(), uuid4()
            await connection.execute(
                sa.insert(Project).values(id=project_id, name="Synthetic project")
            )
            role = f"noinxtrace_runtime_{uuid4().hex}"
            await connection.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN")
            await connection.exec_driver_sql(
                "REVOKE CREATE ON SCHEMA public FROM PUBLIC"
            )
            await connection.exec_driver_sql(
                f"REVOKE TEMPORARY ON DATABASE {migrated_database.database} FROM PUBLIC"
            )
            await connection.exec_driver_sql(f"GRANT USAGE ON SCHEMA public TO {role}")
            await connection.exec_driver_sql(
                f"GRANT SELECT, INSERT, UPDATE ON traces TO {role}"
            )
            await connection.exec_driver_sql(f"GRANT SELECT, INSERT ON spans TO {role}")
            await connection.exec_driver_sql(f"SET LOCAL ROLE {role}")
            assert await connection.scalar(sa.text("SELECT current_user")) == role

            await connection.execute(
                sa.insert(Trace).values(
                    project_id=project_id, trace_id=trace_id, started_at=STARTED_AT
                )
            )
            await connection.execute(span_insert(project_id, trace_id))
            await connection.execute(
                sa.update(Trace)
                .where(Trace.project_id == project_id, Trace.trace_id == trace_id)
                .values(span_count=1, updated_at=sa.func.now())
            )
            assert await connection.scalar(sa.select(Trace.span_count)) == 1
            assert (
                await connection.scalar(sa.select(sa.func.count()).select_from(Span))
                == 1
            )

            for statement in (
                sa.update(Span).values(name="changed"),
                sa.delete(Span),
                sa.delete(Trace),
                sa.delete(Project),
                sa.text("TRUNCATE spans"),
                sa.text("ALTER TABLE spans ADD COLUMN forbidden integer"),
                sa.text("CREATE TABLE public.forbidden (id integer)"),
                sa.text("CREATE TEMP TABLE forbidden (id integer)"),
            ):
                await assert_rejected(connection, statement, "42501")
            # Rolling back the enclosing transaction also removes the test role.
            await connection.rollback()

    asyncio.run(exercise())


def test_ranges_and_optional_payloads(migrated_database, db_connect):
    async def exercise():
        async with db_connect(migrated_database) as connection:
            project_id, trace_id, span_id = uuid4(), uuid4(), uuid4()
            await seed_trace(connection, project_id, trace_id)
            await connection.execute(
                sa.text("SET LOCAL TIME ZONE 'Pacific/Kiritimati'")
            )
            invalid = [
                ("duration_ns", -1, "duration_ns"),
                ("duration_ns", 86_400_000_000_001, "duration_ns"),
                ("kind", "invalid", "kind"),
                ("status", "invalid", "status"),
                ("name", "", "name"),
                ("capture_policy_version", 0, "capture_policy_version"),
                ("capture_policy_version", 65_536, "capture_policy_version"),
                ("input_tokens", -1, "input_tokens"),
                ("output_tokens", -1, "output_tokens"),
                (
                    "started_at",
                    datetime(1999, 12, 31, 23, 59, 59, tzinfo=UTC),
                    "started_at",
                ),
                ("started_at", datetime(2100, 1, 1, tzinfo=UTC), "started_at"),
                ("parent_span_id", span_id, "parent"),
                ("attributes", [], "attributes"),
                ("events", {}, "events"),
                ("input", "invalid", "input"),
                ("output", [], "output"),
                ("error", [], "error"),
                ("attributes", sa.JSON.NULL, "attributes"),
            ]
            count_spans = sa.select(sa.func.count()).select_from(Span)
            for field, value, constraint in invalid:
                statement = span_insert(
                    project_id, trace_id, span_id=span_id, **{field: value}
                )
                await assert_rejected(
                    connection, statement, "23514", f"ck_spans_{constraint}"
                )
                assert await connection.scalar(count_spans) == 0
            # PostgreSQL enforces the varchar limit before evaluating the CHECK.
            await assert_rejected(
                connection, span_insert(project_id, trace_id, name="x" * 129), "22001"
            )
            assert await connection.scalar(count_spans) == 0
            # Exercise the CHECK directly with the type limit removed inside a savepoint.
            async with connection.begin_nested() as widened:
                await connection.execute(
                    sa.text("ALTER TABLE spans ALTER COLUMN name TYPE text")
                )
                await assert_rejected(
                    connection,
                    span_insert(project_id, trace_id, name="x" * 129),
                    "23514",
                    "ck_spans_name",
                )
                await widened.rollback()

            for counter in (
                "span_count",
                "error_count",
                "input_tokens",
                "output_tokens",
            ):
                await assert_rejected(
                    connection,
                    sa.update(Trace).values({counter: -1}),
                    "23514",
                    f"ck_traces_{counter}",
                )

            payload = {"state": "captured", "value": None}
            await connection.execute(
                span_insert(
                    project_id,
                    trace_id,
                    name="á" * 128,
                    started_at=datetime(2099, 12, 31, 23, 59, 59, 999999, tzinfo=UTC),
                    duration_ns=86_400_000_000_000,
                    capture_policy_version=65_535,
                    attributes=None,
                    input=payload,
                    events=[
                        {"name": "first", "offset_ns": 0},
                        {"name": "second", "offset_ns": 0},
                    ],
                    output_tokens=0,
                )
            )
            stored = (
                await connection.execute(
                    sa.select(
                        Span.input_tokens, Span.output_tokens, Span.input, Span.events
                    ).where(Span.attributes.is_(None))
                )
            ).one()
            assert stored[:3] == (None, 0, payload)
            assert [event["name"] for event in stored.events] == ["first", "second"]

    asyncio.run(exercise())


def test_project_keys_isolate_identical_ids(migrated_database, db_connect):
    async def exercise():
        async with db_connect(migrated_database) as connection:
            project_a, project_b, shared_trace, shared_span = (
                uuid4() for _ in range(4)
            )
            await seed_trace(connection, project_a, shared_trace)
            await seed_trace(connection, project_b, shared_trace)
            for project in (project_a, project_b):
                await connection.execute(
                    span_insert(project, shared_trace, span_id=shared_span)
                )
            for model, identifier in (
                (Trace, Trace.trace_id == shared_trace),
                (Span, Span.span_id == shared_span),
            ):
                rows = await connection.scalars(
                    sa.select(model.project_id).where(identifier)
                )
                assert set(rows) == {project_a, project_b}
            await assert_rejected(
                connection,
                span_insert(project_a, shared_trace, span_id=shared_span),
                "23505",
            )

            trace_only_in_b = uuid4()
            await connection.execute(
                sa.insert(Trace).values(
                    project_id=project_b,
                    trace_id=trace_only_in_b,
                    started_at=STARTED_AT,
                )
            )
            await assert_rejected(
                connection,
                span_insert(project_a, trace_only_in_b),
                "23503",
                "fk_spans_project_id_trace_id_traces",
            )
            await assert_rejected(
                connection,
                sa.insert(Trace).values(
                    project_id=uuid4(), trace_id=uuid4(), started_at=STARTED_AT
                ),
                "23503",
                "fk_traces_project_id_projects",
            )

    asyncio.run(exercise())


def test_out_of_order_parent_resolution(migrated_database, db_connect):
    resolve_parent = sa.text("""
        SELECT parent.span_id
        FROM spans AS child
        JOIN spans AS parent
          ON (parent.project_id, parent.trace_id, parent.span_id)
           = (child.project_id, child.trace_id, child.parent_span_id)
        WHERE child.project_id = :project_id AND child.trace_id = :trace_id
          AND child.span_id = :child_id
    """)

    async def exercise():
        async with db_connect(migrated_database) as connection:
            project_a, project_b, trace_id, other_trace = (uuid4() for _ in range(4))
            child_id, parent_id, unresolved_child, wrong_trace_parent = (
                uuid4() for _ in range(4)
            )
            await seed_trace(connection, project_a, trace_id)
            await seed_trace(connection, project_b, trace_id)
            await connection.execute(
                sa.insert(Trace).values(
                    project_id=project_a, trace_id=other_trace, started_at=STARTED_AT
                )
            )
            await connection.execute(
                span_insert(
                    project_a, trace_id, span_id=child_id, parent_span_id=parent_id
                )
            )
            await connection.execute(
                span_insert(
                    project_a,
                    trace_id,
                    span_id=unresolved_child,
                    parent_span_id=wrong_trace_parent,
                )
            )
            await connection.commit()

            child_scope = {
                "project_id": project_a,
                "trace_id": trace_id,
                "child_id": child_id,
            }
            wrong_trace_scope = child_scope | {"child_id": unresolved_child}
            assert await connection.scalar(resolve_parent, child_scope) is None
            await connection.execute(
                span_insert(project_b, trace_id, span_id=parent_id)
            )
            await connection.execute(
                span_insert(project_a, other_trace, span_id=wrong_trace_parent)
            )
            assert await connection.scalar(resolve_parent, child_scope) is None
            assert await connection.scalar(resolve_parent, wrong_trace_scope) is None
            await connection.commit()

            await connection.execute(
                span_insert(project_a, trace_id, span_id=parent_id)
            )
            await connection.commit()
            assert await connection.scalar(resolve_parent, child_scope) == parent_id
            assert await connection.scalar(resolve_parent, wrong_trace_scope) is None

    asyncio.run(exercise())
