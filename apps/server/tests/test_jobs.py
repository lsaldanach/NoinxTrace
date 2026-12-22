from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from io import StringIO
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from app.db.models import Job, ProjectJobBudget
from app.jobs.service import JobIntent, JobService

PREVIOUS = "0004_ingest_fingerprint"
REVISION = "0005_jobs"


@pytest.mark.parametrize(
    "changes",
    [
        {"ceiling_units": -1},
        {"ceiling_units": True},
        {"ceiling_units": 1.0},
        {"ceiling_units": 1 << 63},
        {"currency": "usd"},
        {"request_digest": b"short"},
        {"operation": "unknown"},
    ],
)
def test_job_intent_rejects_invalid_cost_currency_digest_and_operation(changes):
    intent = JobIntent(
        uuid4(),
        uuid4(),
        "evaluation",
        uuid4(),
        uuid4(),
        sha256(b"synthetic request").digest(),
        "USD",
        0,
    )
    with pytest.raises(ValueError):
        replace(intent, **changes)


@pytest.mark.parametrize("duration", [timedelta(0), timedelta(minutes=16)])
def test_lease_duration_is_bounded(duration):
    with pytest.raises(ValueError, match="lease duration"):
        JobService(None, authorize=None, lease_duration=duration)


def test_jobs_migration_sql_matches_models_and_reverses_in_dependency_order(
    monkeypatch,
):
    # Alembic's offline mode needs a dialect URL and opens no connection.
    monkeypatch.setenv("NOINXTRACE_DATABASE_URL", "postgresql+asyncpg://")
    config = Config(Path(__file__).resolve().parents[1] / "alembic.ini")
    config.output_buffer = StringIO()
    scripts = ScriptDirectory.from_config(config)
    assert scripts.get_revision(REVISION).down_revision == PREVIOUS

    command.upgrade(config, f"{PREVIOUS}:{REVISION}", sql=True)
    upgrade = config.output_buffer.getvalue()
    dialect = postgresql.dialect()
    for model in (ProjectJobBudget, Job):
        table = model.__table__
        expected = str(CreateTable(table).compile(dialect=dialect)).strip()
        for line in expected.splitlines():
            assert line.strip().rstrip(",") in upgrade
        for index in table.indexes:
            if index.name in {"ix_jobs_evaluation_run", "ix_jobs_unfinished"}:
                continue  # added by later revisions, checked below
            assert str(CreateIndex(index).compile(dialect=dialect)) in upgrade

    config.output_buffer = StringIO()
    command.upgrade(config, "0009_replay:0010_eval_runs", sql=True)
    evaluation = config.output_buffer.getvalue()
    index = next(i for i in Job.__table__.indexes if i.name == "ix_jobs_evaluation_run")
    assert str(CreateIndex(index).compile(dialect=dialect)) in evaluation

    config.output_buffer = StringIO()
    command.upgrade(config, "0010_eval_runs:0011_ingest_quota", sql=True)
    index = next(i for i in Job.__table__.indexes if i.name == "ix_jobs_unfinished")
    assert str(CreateIndex(index).compile(dialect=dialect)) in (
        config.output_buffer.getvalue()
    )

    config.output_buffer = StringIO()
    command.downgrade(config, f"{REVISION}:{PREVIOUS}", sql=True)
    downgrade = config.output_buffer.getvalue()
    assert downgrade.index("DROP TABLE jobs;") < downgrade.index(
        "DROP TABLE project_job_budgets;"
    )
