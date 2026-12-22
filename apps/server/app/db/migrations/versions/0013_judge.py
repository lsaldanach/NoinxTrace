"""Opt in to the model judge and store its advisory verdicts."""

import sqlalchemy as sa
from alembic import op

revision = "0013_judge"
down_revision = "0012_retention"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("projects", sa.Column("judge_model", sa.String(128)))
    op.drop_constraint(op.f("ck_jobs_operation"), "jobs", type_="check")
    op.create_check_constraint(
        op.f("ck_jobs_operation"),
        "jobs",
        "operation IN ('replay', 'evaluation', 'judge')",
    )
    op.create_table(
        "eval_judgements",
        sa.Column("project_id", sa.Uuid(), primary_key=True),
        sa.Column("job_id", sa.Uuid(), primary_key=True),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("rubric_version", sa.Integer(), nullable=False),
        sa.Column("judge_version", sa.Integer(), nullable=False),
        sa.Column("provider", sa.String(64), nullable=False),
        sa.Column("model", sa.String(128), nullable=False),
        sa.Column("price_id", sa.Uuid(), sa.ForeignKey("prices.id"), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=False),
        sa.Column("output_tokens", sa.Integer(), nullable=False),
        sa.Column("verdict", sa.String(6), nullable=False),
        sa.Column("score", sa.SmallInteger(), nullable=False),
        sa.Column("uncertainty", sa.String(6), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "job_id"], ["jobs.project_id", "jobs.id"]
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "run_id"], ["eval_runs.project_id", "eval_runs.id"]
        ),
        sa.CheckConstraint("position BETWEEN 1 AND 50", name="position"),
        sa.CheckConstraint(
            "rubric_version >= 1 AND judge_version >= 1", name="versions"
        ),
        sa.CheckConstraint("input_tokens >= 0 AND output_tokens >= 0", name="tokens"),
        sa.CheckConstraint("verdict IN ('pass', 'fail', 'unsure')", name="verdict"),
        sa.CheckConstraint("score BETWEEN 1 AND 5", name="score"),
        sa.CheckConstraint(
            "uncertainty IN ('low', 'medium', 'high')", name="uncertainty"
        ),
    )
    op.create_index(
        "ix_eval_judgements_run", "eval_judgements", ["project_id", "run_id"]
    )
    op.create_index(
        "ix_jobs_judge_source",
        "jobs",
        ["project_id", "source_id", "id"],
        postgresql_where=sa.text("operation = 'judge'"),
    )


def downgrade() -> None:
    op.drop_index("ix_jobs_judge_source", table_name="jobs")
    op.drop_table("eval_judgements")
    op.drop_constraint(op.f("ck_jobs_operation"), "jobs", type_="check")
    # Fails, and rolls everything back, while judge jobs exist. Their
    # reservations and spend history are never discarded to downgrade.
    op.create_check_constraint(
        op.f("ck_jobs_operation"), "jobs", "operation IN ('replay', 'evaluation')"
    )
    op.drop_column("projects", "judge_model")
