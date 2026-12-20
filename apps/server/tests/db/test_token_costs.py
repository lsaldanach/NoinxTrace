"""Reconcile synthetic model usage through ingestion and dashboard reads."""

import asyncio
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.db.models import Membership, Price, Span, Trace, UsageEstimate
from app.ingest import storage
from app.ingest.validation import Batch
from tests.db.test_schema import assert_rejected
from tests.db.test_traces_db import (
    AT,
    DAY,
    PAGE_WINDOW,
    endpoint,
    error,
    span,
    write_spans,
)
from tests.test_pricing import rate

PATH = "/v1/metrics"
SECOND = timedelta(seconds=1)


def call(trace, span_id, **overrides):
    fields = {
        "provider": "synthetic",
        "model": "demo",
        "usage": {"input_tokens": 1000, "output_tokens": 500},
    }
    return span(trace, span_id, **(fields | overrides))


def test_pg_metrics_reconcile_retry_overlap_change_and_project_scope(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with endpoint(migrated_database, auth_settings(), peppers) as (
            client,
            sessions,
            project,
            foreign,
        ):
            trace, wrapper, first, second, missing = (uuid4() for _ in range(5))
            change = AT + SECOND
            async with sessions.begin() as db:
                db.add_all(
                    [
                        rate(effective_from=AT, effective_until=change),
                        rate(
                            version="v2",
                            effective_from=change,
                            effective_until=None,
                            input_per_million=Decimal(4),
                            output_per_million=Decimal(8),
                        ),
                    ]
                )
            # A model wrapper initially looks like a leaf. Its children arrive later.
            await write_spans(
                sessions, project, call(trace, wrapper, duration_ns=3_000_000_000)
            )
            a = call(trace, first, parent=wrapper, duration_ns=2_000_000_000)
            b = call(
                trace,
                second,
                parent=wrapper,
                start=change + timedelta(microseconds=1),
                duration_ns=2_000_000_007,
            )
            partial = call(
                trace,
                missing,
                parent=wrapper,
                usage={"input_tokens": 7},
                duration_ns=5,
            )
            batch = Batch(str(uuid4()), [b, a, partial, a])
            ack = await storage.commit_batch(sessions, project, batch)
            assert (ack["accepted"], ack["duplicates"]) == (3, 1)
            # Replaying under a newer applicable price must preserve both snapshots.
            async with sessions.begin() as db:
                db.add(
                    rate(
                        version="v3",
                        effective_from=change + timedelta(microseconds=1),
                        effective_until=None,
                        currency="EUR",
                    )
                )
            retry = await storage.commit_batch(sessions, project, batch)
            assert (retry["accepted"], retry["duplicates"]) == (0, 4)
            await write_spans(
                sessions,
                foreign,
                call(trace, first, start=change + SECOND),
                call(trace, uuid4(), parent=second),
            )
            # A child in a different trace also cannot suppress a leaf.
            other = uuid4()
            await write_spans(
                sessions,
                project,
                call(other, uuid4(), parent=first, start=change + SECOND),
            )
            params = {"project_id": str(project), "trace_id": str(trace)}
            response = await client.get(PATH, params=params)
            assert response.status_code == 200
            body = response.json()
            spend = body.pop("estimated_spend")
            assert body == {
                "trace_count": 1,
                "elapsed_trace_ns_sum": 3_000_001_007,
                "span_duration_ns_sum": 7_000_000_012,
                "leaf_model_calls": 3,
                "known_input_tokens": 2007,
                "known_output_tokens": 1000,
                "missing_input_calls": 0,
                "missing_output_calls": 1,
                "unknown_cost_calls": 1,
                "unknown_cost_by_reason": {"missing_usage": 1},
            }
            # (1000*2 + 500*6)/1M = .005 and (1000*4 + 500*8)/1M = .008.
            assert [
                (r["price_version"], r["currency"], Decimal(r["amount"])) for r in spend
            ] == [
                ("v1", "USD", Decimal("0.005")),
                ("v2", "USD", Decimal("0.008")),
            ]
            assert all(r["estimated_calls"] == 1 for r in spend)
            window = {"project_id": str(project), **PAGE_WINDOW}
            summary = (await client.get(PATH, params=window)).json()
            assert summary["trace_count"] == 2
            assert summary["elapsed_trace_ns_sum"] == 3_000_001_011
            assert summary["estimated_spend"][1:] == spend
            euro = summary["estimated_spend"][0]
            assert euro["currency"] == "EUR" and Decimal(euro["amount"]) == Decimal(
                "0.005"
            )
            error(
                await client.get(PATH, params={**params, "project_id": str(foreign)}),
                404,
                "forbidden",
            )
            async with sessions.begin() as db:
                await db.execute(
                    sa.delete(Membership).where(Membership.project_id == project)
                )
            error(await client.get(PATH, params=params), 404, "forbidden")

    asyncio.run(exercise())


def test_pg_missing_rates_legacy_spans_and_atomic_failure(
    migrated_database, auth_settings, peppers, monkeypatch
):
    async def exercise():
        async with endpoint(migrated_database, auth_settings(), peppers) as (
            client,
            sessions,
            project,
            _,
        ):
            trace, legacy, unpriced, expired = (uuid4() for _ in range(4))
            async with sessions.begin() as db:
                db.add(rate(effective_from=AT, effective_until=AT + DAY))
                db.add(Trace(project_id=project, trace_id=trace, started_at=AT))
                await db.flush()
                db.add(
                    Span(
                        project_id=project,
                        trace_id=trace,
                        span_id=legacy,
                        name="legacy",
                        kind="model",
                        status="success",
                        started_at=AT,
                        duration_ns=2,
                        capture_policy_version=1,
                    )
                )
            await write_spans(
                sessions,
                project,
                call(trace, unpriced, model="unknown"),
                call(trace, expired, start=AT + DAY),
                span(trace, uuid4()),
                call(trace, uuid4(), kind="tool"),
            )
            params = {"project_id": str(project), "trace_id": str(trace)}
            result = (await client.get(PATH, params=params)).json()
            assert result["estimated_spend"] == []
            assert result["unknown_cost_by_reason"] == {
                "missing_price": 2,
                "missing_usage": 1,
                "not_estimated": 1,
            }
            assert result["known_input_tokens"] == 2000
            assert result["missing_input_calls"] == 2
            async with sessions.begin() as db:
                rows = (await db.scalars(sa.select(UsageEstimate))).all()
                assert len(rows) == 3 and all(row.amount is None for row in rows)

            async def fail_after_estimate(*args):
                raise RuntimeError("synthetic failure")

            monkeypatch.setattr(storage, "_update_traces", fail_after_estimate)
            failed = uuid4()
            with pytest.raises(RuntimeError, match="synthetic failure"):
                await write_spans(sessions, project, call(trace, failed))
            async with sessions.begin() as db:
                assert await db.get(Span, (project, failed)) is None
                assert await db.get(UsageEstimate, (project, failed)) is None

    asyncio.run(exercise())


def test_pg_price_constraints(migrated_database, db_connect):
    async def exercise():
        async with db_connect(migrated_database) as connection:
            for invalid in [
                {"input_per_million": Decimal(-1)},
                {"output_per_million": Decimal("NaN")},
                {"currency": "usd"},
                {"effective_until": AT},
                {"version": ""},
            ]:
                price = rate(
                    effective_from=AT, **({"effective_until": AT + DAY} | invalid)
                )
                values = {
                    column.name: getattr(price, column.name)
                    for column in Price.__table__.columns
                }
                await assert_rejected(
                    connection, sa.insert(Price).values(**values), "23514"
                )

    asyncio.run(exercise())
