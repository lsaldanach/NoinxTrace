"""Add opt-in lifecycle maintenance and project-scoped trace deletion markers."""

import sqlalchemy as sa
from alembic import op

revision = "0012_retention"
down_revision = "0011_ingest_quota"
branch_labels = None
depends_on = None

INDEXES = (
    (
        "ix_deleted_spans_project_time",
        "deleted_spans",
        ("project_id", "deleted_at", "span_id"),
        None,
    ),
    (
        "ix_trace_deletions_pending",
        "trace_deletions",
        ("project_id", "marked_at", "trace_id"),
        "completed_at IS NULL",
    ),
    (
        "ix_trace_deletions_completed",
        "trace_deletions",
        ("project_id", "completed_at", "trace_id"),
        None,
    ),
    (
        "ix_retention_events_project_time",
        "retention_events",
        ("project_id", "occurred_at", "id"),
        None,
    ),
    (
        "ix_dataset_revisions_project_created",
        "dataset_revisions",
        ("project_id", "created_at", "id"),
        None,
    ),
    (
        "ix_dataset_cases_source_trace",
        "dataset_cases",
        ("project_id", "source_trace_id", "revision_id"),
        None,
    ),
    (
        "ix_jobs_replay_source",
        "jobs",
        ("project_id", "source_id", "id"),
        "operation = 'replay'",
    ),
    (
        "ix_jobs_terminal_created",
        "jobs",
        ("project_id", "created_at", "id"),
        "state IN ('succeeded', 'failed', 'cancelled')",
    ),
    ("ix_eval_runs_revision", "eval_runs", ("project_id", "revision_id", "id"), None),
    ("ix_eval_runs_baseline", "eval_runs", ("project_id", "baseline_run_id"), None),
)


def upgrade() -> None:
    op.add_column("projects", sa.Column("ingest_before", sa.DateTime(timezone=True)))
    op.add_column("projects", sa.Column("dataset_before", sa.DateTime(timezone=True)))
    op.create_table(
        "trace_deletions",
        sa.Column(
            "project_id", sa.Uuid(), sa.ForeignKey("projects.id"), primary_key=True
        ),
        sa.Column("trace_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "marked_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("actor_id", sa.Uuid()),
        sa.Column("reason", sa.String(9), nullable=False),
        sa.CheckConstraint("reason IN ('request', 'expiry', 'restore')", name="reason"),
    )
    op.create_table(
        "retention_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "project_id", sa.Uuid(), sa.ForeignKey("projects.id"), nullable=False
        ),
        sa.Column("data_class", sa.String(16), nullable=False),
        sa.Column("removed", sa.Integer(), nullable=False),
        sa.Column("policy_version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("age_days", sa.Integer()),
        sa.Column("boundary", sa.DateTime(timezone=True)),
        sa.Column(
            "occurred_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_table(
        "deleted_spans",
        sa.Column(
            "project_id", sa.Uuid(), sa.ForeignKey("projects.id"), primary_key=True
        ),
        sa.Column("span_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "deleted_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    for name, table, columns, predicate in INDEXES:
        op.create_index(
            name,
            table,
            columns,
            postgresql_where=sa.text(predicate) if predicate else None,
        )

    # The function checks that p_actor names a current admin. It cannot tell who
    # is calling: whoever holds the runtime role can name any admin, so a
    # compromised API process can mark traces under false authorship.
    op.execute("""
        CREATE FUNCTION public.request_trace_deletion(p_project uuid, p_trace uuid, p_actor uuid)
        RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        BEGIN
            PERFORM pg_advisory_xact_lock(hashtextextended('search-text:' || p_project::text, 0));
            IF NOT EXISTS (
                SELECT 1 FROM public.memberships AS m
                JOIN public.principals AS p ON p.id = m.principal_id
                WHERE m.project_id = p_project AND m.principal_id = p_actor
                    AND m.role = 'admin' AND p.disabled_at IS NULL
            ) THEN
                RETURN 'forbidden';
            END IF;
            IF EXISTS (
                SELECT 1 FROM public.trace_deletions
                WHERE project_id = p_project AND trace_id = p_trace
            ) THEN
                RETURN 'accepted';
            END IF;
            INSERT INTO public.trace_deletions(project_id, trace_id, actor_id, reason)
            SELECT project_id, trace_id, p_actor, 'request'
            FROM public.traces WHERE project_id = p_project AND trace_id = p_trace
            ON CONFLICT DO NOTHING;
            IF FOUND THEN
                RETURN 'accepted';
            END IF;
            RETURN 'missing';
        END;
        $$
        """)
    op.execute(
        "REVOKE ALL ON FUNCTION public.request_trace_deletion(uuid, uuid, uuid) FROM PUBLIC"
    )


def downgrade() -> None:
    op.execute("DROP FUNCTION public.request_trace_deletion(uuid, uuid, uuid)")
    for name, table, _, _ in reversed(INDEXES):
        op.drop_index(name, table_name=table)
    op.drop_table("retention_events")
    op.drop_table("deleted_spans")
    op.drop_table("trace_deletions")
    op.drop_column("projects", "ingest_before")
    op.drop_column("projects", "dataset_before")
