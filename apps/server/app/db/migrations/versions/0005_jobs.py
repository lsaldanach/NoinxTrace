"""Persist versioned jobs and project spend reservations."""

import sqlalchemy as sa
from alembic import op

revision = "0005_jobs"
down_revision = "0004_ingest_fingerprint"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "project_job_budgets",
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("limit_units", sa.BigInteger(), nullable=False),
        sa.Column("held_units", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("spent_units", sa.BigInteger(), server_default="0", nullable=False),
        sa.PrimaryKeyConstraint("project_id", name=op.f("pk_project_job_budgets")),
        sa.UniqueConstraint(
            "project_id",
            "currency",
            name=op.f("uq_project_job_budgets_project_id_currency"),
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_project_job_budgets_project_id_projects"),
        ),
        sa.CheckConstraint(
            "currency ~ '^[A-Z]{3}$'", name=op.f("ck_project_job_budgets_currency")
        ),
        sa.CheckConstraint(
            "limit_units >= 0 AND held_units >= 0 AND spent_units >= 0 AND "
            "spent_units::numeric + held_units <= limit_units",
            name=op.f("ck_project_job_budgets_ceiling"),
        ),
    )
    op.create_table(
        "jobs",
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=False),
        sa.Column("operation", sa.String(10), nullable=False),
        sa.Column("source_id", sa.Uuid(), nullable=False),
        sa.Column("grant_id", sa.Uuid(), nullable=False),
        sa.Column("idempotency_digest", sa.LargeBinary(), nullable=False),
        sa.Column("request_digest", sa.LargeBinary(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("ceiling_units", sa.BigInteger(), nullable=False),
        sa.Column("actual_units", sa.BigInteger()),
        sa.Column("state", sa.String(11), nullable=False),
        sa.Column("lease_version", sa.BigInteger(), nullable=False),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("dispatched_at", sa.DateTime(timezone=True)),
        sa.Column("result_id", sa.Uuid()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("project_id", "id", name=op.f("pk_jobs")),
        sa.ForeignKeyConstraint(
            ["actor_id"], ["principals.id"], name=op.f("fk_jobs_actor_id_principals")
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "currency"],
            ["project_job_budgets.project_id", "project_job_budgets.currency"],
            name=op.f("fk_jobs_project_id_currency_project_job_budgets"),
        ),
        sa.UniqueConstraint(
            "project_id",
            "actor_id",
            "operation",
            "idempotency_digest",
            name=op.f("uq_jobs_project_id_actor_id_operation_idempotency_digest"),
        ),
        sa.CheckConstraint(
            "operation IN ('replay', 'evaluation')", name=op.f("ck_jobs_operation")
        ),
        sa.CheckConstraint(
            "octet_length(idempotency_digest) = 32 AND octet_length(request_digest) = 32",
            name=op.f("ck_jobs_digests"),
        ),
        sa.CheckConstraint(
            "ceiling_units >= 0 AND actual_units BETWEEN 0 AND ceiling_units",
            name=op.f("ck_jobs_reservation"),
        ),
        sa.CheckConstraint(
            "state IN ('queued', 'leased', 'dispatching', 'uncertain', "
            "'succeeded', 'failed', 'cancelled')",
            name=op.f("ck_jobs_state"),
        ),
        sa.CheckConstraint(
            "lease_version >= 0 AND "
            "((state IN ('leased', 'dispatching')) = (lease_until IS NOT NULL))",
            name=op.f("ck_jobs_lease"),
        ),
        sa.CheckConstraint(
            "(state NOT IN ('dispatching', 'uncertain') OR dispatched_at IS NOT NULL) AND "
            "(state NOT IN ('queued', 'leased', 'cancelled') OR dispatched_at IS NULL)",
            name=op.f("ck_jobs_dispatch"),
        ),
        sa.CheckConstraint(
            "((state IN ('succeeded', 'failed', 'cancelled')) = (actual_units IS NOT NULL)) AND "
            "(result_id IS NULL OR state = 'succeeded')",
            name=op.f("ck_jobs_settlement"),
        ),
    )
    op.create_index(
        "ix_jobs_queued",
        "jobs",
        ["project_id", "created_at", "id"],
        postgresql_where=sa.text("state = 'queued'"),
    )
    op.create_index(
        "ix_jobs_active_lease",
        "jobs",
        ["project_id", "state", "lease_until", "id"],
        postgresql_where=sa.text("lease_until IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_table("jobs")
    op.drop_table("project_job_budgets")
