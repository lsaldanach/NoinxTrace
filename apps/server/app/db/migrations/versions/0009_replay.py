"""Opt in to model replay and store immutable replay results."""

import sqlalchemy as sa
from alembic import op

revision = "0009_replay"
down_revision = "0008_datasets"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "projects",
        sa.Column(
            "replay_enabled", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )
    op.create_table(
        "replay_results",
        sa.Column("project_id", sa.Uuid(), primary_key=True),
        sa.Column("job_id", sa.Uuid(), primary_key=True),
        sa.Column("source_span_id", sa.Uuid(), nullable=False),
        sa.Column("source_trace_id", sa.Uuid(), nullable=False),
        sa.Column("source_field", sa.String(6), nullable=False, server_default="input"),
        sa.Column("price_id", sa.Uuid(), sa.ForeignKey("prices.id"), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=False),
        sa.Column("output_tokens", sa.Integer(), nullable=False),
        sa.Column("prompt", sa.Text(), nullable=False),
        sa.Column("output", sa.Text()),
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
            ["project_id", "source_span_id", "source_field"],
            [
                "span_search_text.project_id",
                "span_search_text.span_id",
                "span_search_text.field",
            ],
            name="fk_replay_results_source",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("source_field = 'input'", name="source_field"),
        sa.CheckConstraint("octet_length(prompt) BETWEEN 1 AND 4096", name="prompt"),
        sa.CheckConstraint("octet_length(output) BETWEEN 1 AND 16384", name="output"),
        sa.CheckConstraint(
            "input_tokens BETWEEN 0 AND 4352 AND output_tokens BETWEEN 0 AND 512",
            name="tokens",
        ),
    )
    op.create_index(
        "ix_replay_results_source", "replay_results", ["project_id", "source_span_id"]
    )


def downgrade() -> None:
    op.drop_table("replay_results")
    op.drop_column("projects", "replay_enabled")
