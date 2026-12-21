"""Add the opt-in permitted text projection used by trace search."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import TSVECTOR

revision = "0007_search_text"
down_revision = "0006_token_costs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "projects",
        sa.Column(
            "search_text_enabled",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.create_table(
        "span_search_text",
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("span_id", sa.Uuid(), nullable=False),
        sa.Column("field", sa.String(6), nullable=False),
        sa.Column("trace_id", sa.Uuid(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column(
            "document",
            TSVECTOR(),
            sa.Computed("to_tsvector('simple'::regconfig, body)", persisted=True),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint(
            "project_id", "span_id", "field", name=op.f("pk_span_search_text")
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "span_id"],
            ["spans.project_id", "spans.span_id"],
            name=op.f("fk_span_search_text_project_id_span_id_spans"),
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "field IN ('input', 'output')", name=op.f("ck_span_search_text_field")
        ),
        sa.CheckConstraint(
            "char_length(body) BETWEEN 1 AND 16384",
            name=op.f("ck_span_search_text_body"),
        ),
    )
    op.create_index(
        "ix_span_search_text_document",
        "span_search_text",
        ["document"],
        postgresql_using="gin",
    )
    op.create_index(
        "ix_span_search_text_project_time",
        "span_search_text",
        ["project_id", sa.text("started_at DESC"), sa.text("span_id DESC")],
    )


def downgrade() -> None:
    op.drop_table("span_search_text")
    op.drop_column("projects", "search_text_enabled")
