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


LATER_INDEXES = {
    "ix_jobs_judge_source",
    "ix_jobs_evaluation_run",
    "ix_jobs_replay_source",
    "ix_jobs_terminal_created",
    "ix_jobs_unfinished",
}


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
            if "ck_jobs_operation" in line:
                continue  # widened by a later revision, checked below
            assert line.strip().rstrip(",") in upgrade
        for index in table.indexes:
            if index.name in LATER_INDEXES:
                continue  # added by later revisions, checked below
            assert str(CreateIndex(index).compile(dialect=dialect)) in upgrade

    config.output_buffer = StringIO()
    command.upgrade(config, "0009_replay:0010_eval_runs", sql=True)
    evaluation = config.output_buffer.getvalue()
    indexes = {index.name: index for index in Job.__table__.indexes}
    index = indexes["ix_jobs_evaluation_run"]
    assert str(CreateIndex(index).compile(dialect=dialect)) in evaluation

    config.output_buffer = StringIO()
    command.upgrade(config, "0010_eval_runs:0011_ingest_quota", sql=True)
    quota = config.output_buffer.getvalue()
    assert str(CreateIndex(indexes["ix_jobs_unfinished"]).compile(dialect=dialect)) in (
        quota
    )

    config.output_buffer = StringIO()
    command.upgrade(config, "0011_ingest_quota:0012_retention", sql=True)
    retention = config.output_buffer.getvalue()
    for name in ("ix_jobs_replay_source", "ix_jobs_terminal_created"):
        assert str(CreateIndex(indexes[name]).compile(dialect=dialect)) in retention

    config.output_buffer = StringIO()
    command.upgrade(config, "0012_retention:0013_judge", sql=True)
    judging = config.output_buffer.getvalue()
    assert "CHECK (operation IN ('replay', 'evaluation', 'judge'))" in judging
    index = indexes["ix_jobs_judge_source"]
    assert str(CreateIndex(index).compile(dialect=dialect)) in judging

    config.output_buffer = StringIO()
    command.downgrade(config, f"{REVISION}:{PREVIOUS}", sql=True)
    downgrade = config.output_buffer.getvalue()
    assert downgrade.index("DROP TABLE jobs;") < downgrade.index(
        "DROP TABLE project_job_budgets;"
    )
