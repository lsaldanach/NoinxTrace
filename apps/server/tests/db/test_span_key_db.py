"""Dropping the duplicate unique constraint on a populated database."""

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from io import StringIO
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy.exc import DBAPIError

from app.db.models import (
    Price,
    Project,
    Span,
    SpanSearchText,
    Trace,
    UsageEstimate,
)

BEFORE = "0014_encryption"
AFTER = "0015_drop_span_unique"
DUPLICATE = "uq_spans_project_id_span_id"
STARTED_AT = datetime(2025, 1, 1, tzinfo=UTC)
DERIVED = (SpanSearchText, UsageEstimate)

FOREIGN_KEYS = sa.text("""
    SELECT conname, conindid::regclass::text, convalidated,
           pg_get_constraintdef(oid)
    FROM pg_constraint WHERE confrelid = 'spans'::regclass ORDER BY conname
""")
REVISION = sa.text("SELECT version_num FROM alembic_version")


def run(url, db_connect, work):
    async def execute():
        async with db_connect(url) as connection, connection.begin():
            return await work(connection)

    return asyncio.run(execute())


async def seed(connection):
    project, trace, price = uuid4(), uuid4(), uuid4()
    spans = [uuid4() for _ in range(3)]
    await connection.execute(
        sa.insert(Project).values(
            id=project, name="Synthetic project", search_text_enabled=True
        )
    )
    await connection.execute(
        sa.insert(Trace).values(
            project_id=project, trace_id=trace, started_at=STARTED_AT
        )
    )
    await connection.execute(
        sa.insert(Price).values(
            id=price,
            provider="synthetic",
            model="model",
            version="1",
            currency="USD",
            input_per_million=Decimal(1),
            output_per_million=Decimal(2),
            effective_from=STARTED_AT,
        )
    )
    for span in spans:
        key = {"project_id": project, "span_id": span}
        await connection.execute(
            sa.insert(Span).values(
                **key,
                trace_id=trace,
                name="synthetic operation",
                kind="model",
                status="success",
                started_at=STARTED_AT,
                duration_ns=1,
                capture_policy_version=1,
            )
        )
        await connection.execute(
            sa.insert(SpanSearchText).values(
                **key,
                field="input",
                trace_id=trace,
                started_at=STARTED_AT,
                body="synthetic prompt",
            )
        )
        await connection.execute(
            sa.insert(UsageEstimate).values(
                **key, price_id=price, amount=Decimal("0.5"), state="estimated"
            )
        )


async def rows(connection):
    result = {}
    for model in (Span, *DERIVED):
        table = model.__table__
        query = sa.select(table).order_by(*table.primary_key.columns)
        result[table.name] = (await connection.execute(query)).all()
    return result


async def foreign_keys(connection):
    return (await connection.execute(FOREIGN_KEYS)).all()


async def assert_keys_enforced(connection):
    """Orphans and duplicates are refused and a delete cascades. Rolls back."""
    span = (await connection.execute(sa.select(Span.__table__))).mappings().first()
    orphan = {"project_id": span["project_id"], "span_id": uuid4()}
    for sqlstate, statement in (
        (
            "23503",
            sa.insert(SpanSearchText).values(
                **orphan,
                field="input",
                trace_id=span["trace_id"],
                started_at=STARTED_AT,
                body="synthetic orphan",
            ),
        ),
        (
            "23503",
            sa.insert(UsageEstimate).values(**orphan, state="missing_usage"),
        ),
        ("23505", sa.insert(Span).values(dict(span))),
    ):
        with pytest.raises(DBAPIError) as rejected:
            async with connection.begin_nested():
                await connection.execute(statement)
        assert rejected.value.orig.sqlstate == sqlstate
    async with connection.begin_nested() as savepoint:
        await connection.execute(sa.delete(Span).where(Span.span_id == span["span_id"]))
        for model in DERIVED:
            left = await connection.scalar(
                sa.select(sa.func.count())
                .select_from(model)
                .where(model.span_id == span["span_id"])
            )
            assert left == 0
        await savepoint.rollback()


async def state(connection):
    await assert_keys_enforced(connection)
    return await rows(connection), await foreign_keys(connection)


async def has_duplicate(connection):
    return await connection.scalar(
        sa.text("SELECT to_regclass(:name) IS NOT NULL"), {"name": DUPLICATE}
    )


def test_upgrade_and_downgrade_keep_data_and_keys(
    fresh_database, db_connect, alembic_config
):
    command.upgrade(alembic_config, BEFORE)
    run(fresh_database, db_connect, seed)
    data, keys = run(fresh_database, db_connect, state)
    assert [len(table) for table in data.values()] == [3, 3, 3]
    assert [(key[1], key[2]) for key in keys] == [("pk_spans", True)] * 2

    command.upgrade(alembic_config, AFTER)
    assert run(fresh_database, db_connect, has_duplicate) is False
    assert run(fresh_database, db_connect, state) == (data, keys)
    alembic_config.stdout = StringIO()
    command.check(alembic_config)

    command.downgrade(alembic_config, BEFORE)
    assert run(fresh_database, db_connect, has_duplicate) is True
    assert run(fresh_database, db_connect, state) == (data, keys)
    command.upgrade(alembic_config, AFTER)
    assert run(fresh_database, db_connect, state) == (data, keys)


def test_keys_bound_to_the_duplicate_move_to_the_primary_key(
    fresh_database, db_connect, alembic_config
):
    """A rebuilt primary key is newer, so later foreign keys pick the duplicate."""

    async def rebind(connection):
        # What REINDEX CONCURRENTLY leaves behind: the other index is now older.
        await connection.exec_driver_sql(
            f"ALTER TABLE spans DROP CONSTRAINT {DUPLICATE}"
        )
        await connection.exec_driver_sql(
            "CREATE TABLE extra_references (project_id uuid, span_id uuid)"
        )
        definitions = await foreign_keys(connection)
        for name, *_ in definitions:
            table = "usage_estimates" if "usage" in name else "span_search_text"
            await connection.exec_driver_sql(
                f"ALTER TABLE {table} DROP CONSTRAINT {name}"
            )
        await connection.exec_driver_sql("ALTER TABLE spans DROP CONSTRAINT pk_spans")
        await connection.exec_driver_sql(
            f"ALTER TABLE spans ADD CONSTRAINT {DUPLICATE} UNIQUE (project_id, span_id)"
        )
        await connection.exec_driver_sql(
            "ALTER TABLE spans ADD CONSTRAINT pk_spans PRIMARY KEY (project_id, span_id)"
        )
        for name, _, _, definition in definitions:
            table = "usage_estimates" if "usage" in name else "span_search_text"
            await connection.exec_driver_sql(
                f"ALTER TABLE {table} ADD CONSTRAINT {name} {definition}"
            )
        # A deferrable key with reordered columns, and one never validated.
        await connection.exec_driver_sql(
            "ALTER TABLE extra_references ADD CONSTRAINT fk_extra_deferred "
            "FOREIGN KEY (span_id, project_id) REFERENCES spans (span_id, project_id) "
            "ON DELETE SET NULL DEFERRABLE INITIALLY DEFERRED"
        )
        await connection.exec_driver_sql(
            "ALTER TABLE extra_references ADD CONSTRAINT fk_extra_unvalidated "
            "FOREIGN KEY (project_id, span_id) REFERENCES spans (project_id, span_id) "
            "NOT VALID"
        )

    command.upgrade(alembic_config, BEFORE)
    run(fresh_database, db_connect, seed)
    run(fresh_database, db_connect, rebind)
    data, keys = run(fresh_database, db_connect, state)
    assert [key[1] for key in keys] == [DUPLICATE] * 4

    command.upgrade(alembic_config, AFTER)
    after_data, after_keys = run(fresh_database, db_connect, state)
    assert after_data == data
    assert [key[1] for key in after_keys] == ["pk_spans"] * 4
    # Names, columns, actions, deferral and validation state are unchanged.
    assert [(k[0], k[2], k[3]) for k in after_keys] == [
        (k[0], k[2], k[3]) for k in keys
    ]


def test_blocked_upgrade_changes_nothing_and_can_be_retried(
    fresh_database, db_connect, alembic_config
):
    command.upgrade(alembic_config, BEFORE)
    run(fresh_database, db_connect, seed)

    async def upgrade_while_a_reader_is_open():
        async with db_connect(fresh_database) as reader, reader.begin():
            await reader.execute(sa.select(sa.func.count()).select_from(Span))
            with pytest.raises(DBAPIError) as blocked:
                await asyncio.to_thread(command.upgrade, alembic_config, AFTER)
            assert blocked.value.orig.sqlstate == "55P03"

    asyncio.run(upgrade_while_a_reader_is_open())

    async def revision(connection):
        return await connection.scalar(REVISION)

    assert run(fresh_database, db_connect, revision) == BEFORE
    assert run(fresh_database, db_connect, has_duplicate) is True
    command.upgrade(alembic_config, AFTER)
    assert run(fresh_database, db_connect, has_duplicate) is False
