"""Create project-scoped trace storage."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0001_baseline"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "projects",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_projects")),
    )
    op.create_table(
        "traces",
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("trace_id", sa.Uuid(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("span_count", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("error_count", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("input_tokens", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("output_tokens", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("project_id", "trace_id", name=op.f("pk_traces")),
        sa.ForeignKeyConstraint(
            ["project_id"], ["projects.id"], name=op.f("fk_traces_project_id_projects")
        ),
        sa.CheckConstraint("span_count >= 0", name=op.f("ck_traces_span_count")),
        sa.CheckConstraint("error_count >= 0", name=op.f("ck_traces_error_count")),
        sa.CheckConstraint("input_tokens >= 0", name=op.f("ck_traces_input_tokens")),
        sa.CheckConstraint("output_tokens >= 0", name=op.f("ck_traces_output_tokens")),
    )
    op.create_index(
        "ix_traces_project_time",
        "traces",
        ["project_id", sa.text("started_at DESC"), sa.text("trace_id DESC")],
    )
    op.create_table(
        "spans",
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("span_id", sa.Uuid(), nullable=False),
        sa.Column("trace_id", sa.Uuid(), nullable=False),
        sa.Column("parent_span_id", sa.Uuid(), nullable=True),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("kind", sa.String(9), nullable=False),
        sa.Column("status", sa.String(9), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("duration_ns", sa.BigInteger(), nullable=False),
        sa.Column("provider", sa.String(64), nullable=True),
        sa.Column("model", sa.String(128), nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("attributes", JSONB(none_as_null=True), nullable=True),
        sa.Column("events", JSONB(none_as_null=True), nullable=True),
        sa.Column("input", JSONB(none_as_null=True), nullable=True),
        sa.Column("output", JSONB(none_as_null=True), nullable=True),
        sa.Column("error", JSONB(none_as_null=True), nullable=True),
        sa.Column("capture_policy_version", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("project_id", "span_id", name=op.f("pk_spans")),
        sa.ForeignKeyConstraint(
            ["project_id", "trace_id"],
            ["traces.project_id", "traces.trace_id"],
            name=op.f("fk_spans_project_id_trace_id_traces"),
        ),
        sa.CheckConstraint(
            "parent_span_id IS NULL OR parent_span_id <> span_id",
            name=op.f("ck_spans_parent"),
        ),
        sa.CheckConstraint(
            "char_length(name) BETWEEN 1 AND 128", name=op.f("ck_spans_name")
        ),
        sa.CheckConstraint(
            "kind IN ('agent', 'model', 'tool', 'retrieval', 'custom')",
            name=op.f("ck_spans_kind"),
        ),
        sa.CheckConstraint(
            "status IN ('success', 'error', 'cancelled')", name=op.f("ck_spans_status")
        ),
        sa.CheckConstraint(
            "started_at >= TIMESTAMPTZ '2000-01-01 00:00:00+00' AND "
            "started_at < TIMESTAMPTZ '2100-01-01 00:00:00+00'",
            name=op.f("ck_spans_started_at"),
        ),
        sa.CheckConstraint(
            "duration_ns BETWEEN 0 AND 86400000000000",
            name=op.f("ck_spans_duration_ns"),
        ),
        sa.CheckConstraint("input_tokens >= 0", name=op.f("ck_spans_input_tokens")),
        sa.CheckConstraint("output_tokens >= 0", name=op.f("ck_spans_output_tokens")),
        sa.CheckConstraint(
            "jsonb_typeof(attributes) = 'object'", name=op.f("ck_spans_attributes")
        ),
        sa.CheckConstraint(
            "jsonb_typeof(events) = 'array'", name=op.f("ck_spans_events")
        ),
        sa.CheckConstraint(
            "jsonb_typeof(input) = 'object'", name=op.f("ck_spans_input")
        ),
        sa.CheckConstraint(
            "jsonb_typeof(output) = 'object'", name=op.f("ck_spans_output")
        ),
        sa.CheckConstraint(
            "jsonb_typeof(error) = 'object'", name=op.f("ck_spans_error")
        ),
        sa.CheckConstraint(
            "capture_policy_version BETWEEN 1 AND 65535",
            name=op.f("ck_spans_capture_policy_version"),
        ),
    )
    # PostgreSQL can collapse equivalent keys declared in the same CREATE TABLE.
    op.create_unique_constraint(
        op.f("uq_spans_project_id_span_id"), "spans", ["project_id", "span_id"]
    )
    op.create_index(
        "ix_spans_project_time",
        "spans",
        ["project_id", sa.text("started_at DESC"), sa.text("span_id DESC")],
    )
    op.create_index(
        "ix_spans_project_trace_time",
        "spans",
        ["project_id", "trace_id", "started_at", "span_id"],
    )
    op.create_index(
        "ix_spans_project_trace_parent",
        "spans",
        ["project_id", "trace_id", "parent_span_id"],
    )


def downgrade() -> None:
    op.drop_table("spans")
    op.drop_table("traces")
    op.drop_table("projects")
