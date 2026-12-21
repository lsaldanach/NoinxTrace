"""Exact rate arithmetic, unknown states and offline migration verification."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from app.db.models import Price, UsageEstimate
from app.pricing import estimate, record_estimates
from app.read.metrics import trace_metrics

AT = datetime(2026, 1, 1, tzinfo=UTC)


def rate(**overrides):
    fields = {
        "id": uuid4(),
        "provider": "synthetic",
        "model": "demo",
        "version": "v1",
        "currency": "USD",
        "input_per_million": Decimal(2),
        "output_per_million": Decimal(6),
        "effective_from": AT,
        "effective_until": AT + timedelta(days=1),
    }
    return Price(**(fields | overrides))


def test_exact_cost_and_explicit_zero():
    price = rate()
    assert estimate(1000, 500, AT, price) == ("estimated", price.id, Decimal("0.005"))
    assert estimate(0, 0, AT, price) == ("estimated", price.id, Decimal(0))
    price = rate(
        input_per_million=Decimal("99999999.999999999999"),
        output_per_million=Decimal("0.000000000001"),
    )
    with localcontext() as context:
        context.prec = 6
        assert estimate(2147483647, 1, AT, price)[2] == Decimal(
            "214748364699.999999997852516354"
        )
        assert estimate(0, 1, AT, price)[2] == Decimal("0.000000000000000001")


@pytest.mark.parametrize("counts", [(None, None), (0, None), (None, 7)])
def test_incomplete_usage_has_no_amount(counts):
    assert estimate(*counts, AT, rate()) == ("missing_usage", None, None)


def test_absent_or_expired_price_has_no_amount():
    price = rate()
    missing = ("missing_price", None, None)
    assert estimate(0, 0, AT, None) == missing
    assert estimate(1, 1, AT - timedelta(microseconds=1), price) == missing
    assert estimate(1, 1, price.effective_until, price) == missing


def test_estimate_batch_and_scoped_metrics_with_postgres_query_doubles():
    project, trace, first, second = (uuid4() for _ in range(4))
    price = rate()
    db = AsyncMock()
    db.execute.side_effect = [
        [(first, AT, 1000, 500, price), (second, AT, 7, None, None)],
        None,
        SimpleNamespace(
            one=lambda: SimpleNamespace(trace_count=1, elapsed=8, summed=12)
        ),
        SimpleNamespace(
            all=lambda: [
                SimpleNamespace(
                    state="estimated",
                    calls=1,
                    recorded_inputs=1,
                    recorded_outputs=1,
                    input_tokens=1000,
                    output_tokens=500,
                    amount=Decimal("0.005"),
                    currency="USD",
                    version="v1",
                    provider="synthetic",
                    model="demo",
                ),
                SimpleNamespace(
                    state="missing_usage",
                    calls=1,
                    recorded_inputs=1,
                    recorded_outputs=0,
                    input_tokens=7,
                    output_tokens=None,
                    amount=None,
                ),
            ]
        ),
    ]
    asyncio.run(record_estimates(db, project, [first, second]))
    result = asyncio.run(trace_metrics(db, project, trace, None))
    lookup, insert, timing, usage = db.execute.await_args_list
    dialect = postgresql.dialect()
    for query in (lookup, timing, usage):
        compiled = query.args[0].compile(dialect=dialect)
        assert project in compiled.params.values()
    assert insert.args[1] == [
        {
            "project_id": project,
            "span_id": first,
            "state": "estimated",
            "price_id": price.id,
            "amount": Decimal("0.005"),
        },
        {
            "project_id": project,
            "span_id": second,
            "state": "missing_usage",
            "price_id": None,
            "amount": None,
        },
    ]
    assert result["estimated_spend"] == [
        {
            "currency": "USD",
            "price_version": "v1",
            "provider": "synthetic",
            "model": "demo",
            "estimated_calls": 1,
            "amount": "0.005",
        }
    ]
    assert result["known_input_tokens"] == 1007
    assert result["known_output_tokens"] == 500
    assert result["unknown_cost_calls"] == result["missing_output_calls"] == 1


def test_token_costs_single_head_and_reversible_sql(monkeypatch):
    monkeypatch.setenv("NOINXTRACE_DATABASE_URL", "postgresql+asyncpg://")
    config = Config(Path(__file__).resolve().parents[1] / "alembic.ini")
    scripts = ScriptDirectory.from_config(config)
    assert scripts.get_heads() == ["0007_search_text"]
    assert scripts.get_revision("0007_search_text").down_revision == "0006_token_costs"
    assert scripts.get_revision("0006_token_costs").down_revision == "0005_jobs"
    config.output_buffer = StringIO()
    command.upgrade(config, "0005_jobs:0006_token_costs", sql=True)
    upgrade = config.output_buffer.getvalue()
    for model in (Price, UsageEstimate):
        ddl = CreateTable(model.__table__).compile(dialect=postgresql.dialect())
        for line in str(ddl).splitlines():
            assert line.strip().rstrip(",") in upgrade
    config.output_buffer = StringIO()
    command.downgrade(config, "0006_token_costs:0005_jobs", sql=True)
    downgrade = config.output_buffer.getvalue()
    assert downgrade.index("DROP TABLE usage_estimates;") < downgrade.index(
        "DROP TABLE prices;"
    )
