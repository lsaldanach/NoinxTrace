"""Add immutable project dataset revisions and removable capture snapshots."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0008_datasets"
down_revision = "0007_search_text"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "datasets",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "project_id", sa.Uuid(), sa.ForeignKey("projects.id"), nullable=False
        ),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("project_id", "id"),
        sa.CheckConstraint("char_length(name) > 0", name="name"),
    )
    op.create_table(
        "dataset_revisions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("dataset_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("case_count", sa.Integer(), nullable=False),
        sa.Column(
            "publication_xid",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("txid_current()"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "dataset_id"], ["datasets.project_id", "datasets.id"]
        ),
        sa.UniqueConstraint("dataset_id", "version"),
        sa.UniqueConstraint("project_id", "id", "case_count"),
        sa.CheckConstraint("version > 0", name="version"),
        sa.CheckConstraint("case_count BETWEEN 1 AND 50", name="case_count"),
    )
    op.create_table(
        "dataset_cases",
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("revision_id", sa.Uuid(), primary_key=True),
        sa.Column("position", sa.Integer(), primary_key=True),
        sa.Column("case_count", sa.Integer(), nullable=False),
        sa.Column("provenance", sa.String(9), nullable=False),
        sa.Column("input", JSONB(none_as_null=True)),
        sa.Column("expected_output", JSONB(none_as_null=True)),
        sa.Column("source_trace_id", sa.Uuid()),
        sa.Column("source_span_id", sa.Uuid()),
        sa.ForeignKeyConstraint(
            ["project_id", "revision_id", "case_count"],
            [
                "dataset_revisions.project_id",
                "dataset_revisions.id",
                "dataset_revisions.case_count",
            ],
        ),
        sa.UniqueConstraint("project_id", "revision_id", "position", "source_span_id"),
        sa.CheckConstraint("position BETWEEN 1 AND case_count", name="position"),
        sa.CheckConstraint(
            "(provenance = 'synthetic' AND input IS NOT NULL AND expected_output IS NOT NULL "
            "AND source_trace_id IS NULL AND source_span_id IS NULL) OR "
            "(provenance = 'capture' AND input IS NULL AND expected_output IS NULL "
            "AND source_trace_id IS NOT NULL AND source_span_id IS NOT NULL)",
            name="provenance",
        ),
    )
    op.create_table(
        "dataset_capture_content",
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("revision_id", sa.Uuid(), primary_key=True),
        sa.Column("position", sa.Integer(), primary_key=True),
        sa.Column("source_span_id", sa.Uuid(), nullable=False),
        sa.Column("input_field", sa.String(6), nullable=False, server_default="input"),
        sa.Column(
            "output_field", sa.String(6), nullable=False, server_default="output"
        ),
        sa.Column("input", sa.Text(), nullable=False),
        sa.Column("expected_output", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(
            ["project_id", "revision_id", "position", "source_span_id"],
            [
                "dataset_cases.project_id",
                "dataset_cases.revision_id",
                "dataset_cases.position",
                "dataset_cases.source_span_id",
            ],
            name="fk_dataset_capture_content_case",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "source_span_id", "input_field"],
            [
                "span_search_text.project_id",
                "span_search_text.span_id",
                "span_search_text.field",
            ],
            name="fk_dataset_capture_content_input",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "source_span_id", "output_field"],
            [
                "span_search_text.project_id",
                "span_search_text.span_id",
                "span_search_text.field",
            ],
            name="fk_dataset_capture_content_output",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "input_field = 'input' AND output_field = 'output'", name="fields"
        ),
    )
    op.create_index(
        "ix_dataset_capture_content_source",
        "dataset_capture_content",
        ["project_id", "source_span_id"],
    )
    # Each position is unique and bounded by the declared count. Require every
    # slot to be filled at commit so INSERT cannot extend a published revision.
    op.execute("""
        CREATE FUNCTION public.check_dataset_revision_cases() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog AS $$
        DECLARE
            slots bigint;
            missing_snapshots bigint;
        BEGIN
            SELECT count(*), count(*) FILTER (
                WHERE cases.provenance = 'capture' AND content.position IS NULL
            ) INTO slots, missing_snapshots
            FROM public.dataset_cases AS cases
            LEFT JOIN public.dataset_capture_content AS content
                USING (project_id, revision_id, position)
            WHERE cases.project_id = NEW.project_id AND cases.revision_id = NEW.id;
            IF slots <> NEW.case_count OR missing_snapshots <> 0 THEN
                RAISE EXCEPTION 'incomplete dataset revision' USING ERRCODE = '23514';
            END IF;
            RETURN NULL;
        END;
        $$
        """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER check_dataset_revision_cases
        AFTER INSERT ON dataset_revisions DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION public.check_dataset_revision_cases()
        """)
    # Only the publication transaction can attach a snapshot. Once a source
    # purge removes it, even the runtime role cannot recreate it.
    op.execute("""
        CREATE FUNCTION public.check_dataset_capture_publication() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM public.dataset_revisions
                WHERE project_id = NEW.project_id AND id = NEW.revision_id
                    AND publication_xid = txid_current()
                    AND created_at = transaction_timestamp()
            ) THEN
                RAISE EXCEPTION 'dataset revision already published' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
        """)
    op.execute("""
        CREATE TRIGGER check_dataset_capture_publication
        BEFORE INSERT ON dataset_capture_content
        FOR EACH ROW EXECUTE FUNCTION public.check_dataset_capture_publication()
        """)


def downgrade() -> None:
    op.drop_table("dataset_capture_content")
    op.execute("DROP FUNCTION public.check_dataset_capture_publication()")
    op.drop_table("dataset_cases")
    op.drop_table("dataset_revisions")
    op.execute("DROP FUNCTION public.check_dataset_revision_cases()")
    op.drop_table("datasets")
