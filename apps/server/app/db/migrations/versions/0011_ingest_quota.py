"""Persist ingest token buckets and index unfinished jobs."""

import sqlalchemy as sa
from alembic import op

revision = "0011_ingest_quota"
down_revision = "0010_eval_runs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ingest_quota_buckets",
        sa.Column(
            "project_id",
            sa.Uuid(),
            sa.ForeignKey("projects.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "key_id",
            sa.String(32),
            sa.ForeignKey("ingest_keys.public_id", ondelete="CASCADE"),
        ),
        sa.Column("units", sa.BigInteger(), nullable=False),
        sa.Column("refilled_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("project_id", "key_id", postgresql_nulls_not_distinct=True),
        sa.CheckConstraint("units >= 0", name="units"),
    )
    op.create_index("ix_ingest_quota_buckets_key", "ingest_quota_buckets", ["key_id"])
    # The replay limit counts and the runner polls only unfinished jobs.
    op.create_index(
        "ix_jobs_unfinished",
        "jobs",
        ["operation", "project_id"],
        postgresql_where=sa.text("state IN ('queued', 'leased', 'dispatching')"),
    )


def downgrade() -> None:
    op.drop_index("ix_jobs_unfinished", table_name="jobs")
    op.drop_table("ingest_quota_buckets")
