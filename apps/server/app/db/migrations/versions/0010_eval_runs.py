"""Add frozen regression runs, candidate outputs and per-case results."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0010_eval_runs"
down_revision = "0009_replay"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "eval_runs",
        sa.Column("project_id", sa.Uuid(), primary_key=True),
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("revision_id", sa.Uuid(), nullable=False),
        sa.Column("case_count", sa.Integer(), nullable=False),
        sa.Column(
            "actor_id", sa.Uuid(), sa.ForeignKey("principals.id"), nullable=False
        ),
        sa.Column("label", sa.String(64), nullable=False),
        sa.Column("engine_version", sa.Integer(), nullable=False),
        sa.Column("evaluators", JSONB(), nullable=False),
        sa.Column("evaluator_digest", sa.LargeBinary(), nullable=False),
        sa.Column("candidate_digest", sa.LargeBinary(), nullable=False),
        sa.Column("min_pass_bp", sa.Integer(), nullable=False),
        sa.Column("max_regressions", sa.Integer(), nullable=False),
        sa.Column("baseline_run_id", sa.Uuid()),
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
            ["project_id", "revision_id", "case_count"],
            [
                "dataset_revisions.project_id",
                "dataset_revisions.id",
                "dataset_revisions.case_count",
            ],
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "baseline_run_id", "revision_id", "evaluator_digest"],
            [
                "eval_runs.project_id",
                "eval_runs.id",
                "eval_runs.revision_id",
                "eval_runs.evaluator_digest",
            ],
            name="fk_eval_runs_baseline",
        ),
        sa.UniqueConstraint("project_id", "id", "case_count"),
        sa.UniqueConstraint("project_id", "id", "revision_id", "evaluator_digest"),
        sa.CheckConstraint("char_length(label) BETWEEN 1 AND 64", name="label"),
        sa.CheckConstraint("engine_version >= 1", name="engine_version"),
        sa.CheckConstraint(
            "jsonb_typeof(evaluators) = 'array' AND "
            "jsonb_array_length(evaluators) BETWEEN 1 AND 3",
            name="evaluators",
        ),
        sa.CheckConstraint(
            "octet_length(evaluator_digest) = 32 AND octet_length(candidate_digest) = 32",
            name="digests",
        ),
        sa.CheckConstraint("min_pass_bp BETWEEN 0 AND 10000", name="min_pass_bp"),
        sa.CheckConstraint("max_regressions BETWEEN 0 AND 50", name="max_regressions"),
        sa.CheckConstraint(
            "baseline_run_id IS NULL OR baseline_run_id <> id", name="baseline"
        ),
    )
    op.create_index(
        "ix_eval_runs_project_created",
        "eval_runs",
        ["project_id", "created_at", "id"],
    )
    op.create_table(
        "eval_run_outputs",
        sa.Column("project_id", sa.Uuid(), primary_key=True),
        sa.Column("run_id", sa.Uuid(), primary_key=True),
        sa.Column("position", sa.Integer(), primary_key=True),
        sa.Column("capture_revision_id", sa.Uuid()),
        sa.Column("output", JSONB(none_as_null=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["project_id", "run_id"], ["eval_runs.project_id", "eval_runs.id"]
        ),
        sa.ForeignKeyConstraint(
            ["capture_revision_id", "position"],
            ["dataset_capture_content.revision_id", "dataset_capture_content.position"],
            name="fk_eval_run_outputs_capture",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("position BETWEEN 1 AND 50", name="position"),
        sa.CheckConstraint("octet_length(output::text) <= 262144", name="output"),
    )
    op.create_index(
        "ix_eval_run_outputs_capture",
        "eval_run_outputs",
        ["capture_revision_id", "position"],
        postgresql_where=sa.text("capture_revision_id IS NOT NULL"),
    )
    op.create_table(
        "eval_results",
        sa.Column("project_id", sa.Uuid(), primary_key=True),
        sa.Column("run_id", sa.Uuid(), primary_key=True),
        sa.Column("position", sa.Integer(), primary_key=True),
        sa.Column("evaluator_index", sa.SmallInteger(), primary_key=True),
        sa.Column("kind", sa.String(13), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(7), nullable=False),
        sa.Column("code", sa.String(24)),
        sa.ForeignKeyConstraint(
            ["project_id", "run_id"], ["eval_runs.project_id", "eval_runs.id"]
        ),
        sa.CheckConstraint("position BETWEEN 1 AND 50", name="position"),
        sa.CheckConstraint("evaluator_index BETWEEN 0 AND 2", name="evaluator_index"),
        sa.CheckConstraint("version >= 1", name="version"),
        sa.CheckConstraint(
            "kind IN ('exact_match', 'json_validity', 'bounded_regex')", name="kind"
        ),
        sa.CheckConstraint(
            "status IN ('pass', 'fail', 'error', 'skipped')", name="status"
        ),
        sa.CheckConstraint(
            "(status = 'pass' AND code IS NULL) OR "
            "(status = 'fail' AND (code IS NULL OR code = 'invalid_json')) OR "
            "(status IN ('error', 'skipped') AND code IS NOT NULL)",
            name="code",
        ),
    )
    op.create_table(
        "eval_summaries",
        sa.Column("project_id", sa.Uuid(), primary_key=True),
        sa.Column("run_id", sa.Uuid(), primary_key=True),
        sa.Column("case_count", sa.Integer(), nullable=False),
        sa.Column("outcome", sa.String(9), nullable=False),
        sa.Column("pass_count", sa.Integer(), nullable=False),
        sa.Column("fail_count", sa.Integer(), nullable=False),
        sa.Column("error_count", sa.Integer(), nullable=False),
        sa.Column("skipped_count", sa.Integer(), nullable=False),
        sa.Column("regressed_count", sa.Integer(), nullable=False),
        sa.Column("reasons", JSONB(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "run_id", "case_count"],
            ["eval_runs.project_id", "eval_runs.id", "eval_runs.case_count"],
        ),
        sa.CheckConstraint("outcome IN ('passed', 'regressed')", name="outcome"),
        sa.CheckConstraint(
            "pass_count >= 0 AND fail_count >= 0 AND error_count >= 0 AND "
            "skipped_count >= 0 AND regressed_count >= 0 AND "
            "pass_count + fail_count + error_count + skipped_count = case_count AND "
            "regressed_count <= case_count",
            name="counts",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(reasons) = 'array' AND jsonb_array_length(reasons) <= 4 AND "
            "((outcome = 'passed') = (jsonb_array_length(reasons) = 0))",
            name="reasons",
        ),
    )
    op.create_index(
        "ix_jobs_evaluation_run",
        "jobs",
        ["project_id", "grant_id"],
        postgresql_where=sa.text("operation = 'evaluation'"),
    )
    # Protect publication and link capture candidates to the snapshot's lifetime.
    op.execute("""
        CREATE FUNCTION public.check_eval_output_publication() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        DECLARE
            case_revision uuid;
            case_provenance text;
        BEGIN
            SELECT runs.revision_id, cases.provenance INTO case_revision, case_provenance
            FROM public.eval_runs AS runs
            JOIN public.dataset_cases AS cases ON cases.project_id = runs.project_id
                AND cases.revision_id = runs.revision_id AND cases.position = NEW.position
            WHERE runs.project_id = NEW.project_id AND runs.id = NEW.run_id
                AND runs.publication_xid = txid_current()
                AND runs.created_at = transaction_timestamp();
            IF NOT FOUND OR EXISTS (
                SELECT 1 FROM public.jobs
                WHERE project_id = NEW.project_id AND grant_id = NEW.run_id
                    AND operation = 'evaluation' AND state IN ('succeeded', 'failed', 'cancelled')
            ) THEN
                RAISE EXCEPTION 'invalid eval output publication' USING ERRCODE = '23514';
            END IF;
            NEW.capture_revision_id := NULL;
            IF case_provenance = 'capture' THEN
                SELECT snapshots.revision_id INTO NEW.capture_revision_id
                FROM public.dataset_capture_content AS snapshots
                JOIN public.projects AS projects ON projects.id = snapshots.project_id
                WHERE snapshots.project_id = NEW.project_id AND snapshots.revision_id = case_revision
                    AND snapshots.position = NEW.position AND projects.search_text_enabled
                FOR KEY SHARE OF snapshots;
                IF NOT FOUND THEN
                    RETURN NULL;
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$
        """)
    op.execute("""
        CREATE TRIGGER check_eval_output_publication
        BEFORE INSERT ON eval_run_outputs
        FOR EACH ROW EXECUTE FUNCTION public.check_eval_output_publication()
        """)
    op.execute("""
        CREATE FUNCTION public.discard_settled_eval_outputs() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        BEGIN
            DELETE FROM public.eval_run_outputs
            WHERE project_id = NEW.project_id AND run_id = NEW.grant_id;
            RETURN NULL;
        END;
        $$
        """)
    op.execute("""
        CREATE TRIGGER discard_settled_eval_outputs
        AFTER UPDATE OF state ON public.jobs
        FOR EACH ROW WHEN (
            NEW.operation = 'evaluation' AND NEW.state IN ('succeeded', 'failed', 'cancelled')
            AND OLD.state IS DISTINCT FROM NEW.state
        ) EXECUTE FUNCTION public.discard_settled_eval_outputs()
        """)
    # Verdict publication and result insertion must lock the same parent.
    op.execute("""
        CREATE FUNCTION public.check_eval_result_open() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        DECLARE
            cases integer;
            evaluators integer;
        BEGIN
            SELECT runs.case_count, jsonb_array_length(runs.evaluators) INTO cases, evaluators
            FROM public.eval_runs AS runs
            WHERE runs.project_id = NEW.project_id AND runs.id = NEW.run_id
            FOR NO KEY UPDATE;
            IF TG_TABLE_NAME = 'eval_results' AND EXISTS (
                SELECT 1 FROM public.eval_summaries
                WHERE project_id = NEW.project_id AND run_id = NEW.run_id
            ) THEN
                RAISE EXCEPTION 'eval run already summarized' USING ERRCODE = '23514';
            END IF;
            IF TG_TABLE_NAME = 'eval_results' THEN
                IF cases IS NULL OR NEW.position > cases OR NEW.evaluator_index >= evaluators THEN
                    RAISE EXCEPTION 'eval result outside run bounds' USING ERRCODE = '23514';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$
        """)
    op.execute("""
        CREATE TRIGGER check_eval_result_open
        BEFORE INSERT ON eval_results
        FOR EACH ROW EXECUTE FUNCTION public.check_eval_result_open()
        """)
    op.execute("""
        CREATE TRIGGER lock_eval_summary_run
        BEFORE INSERT ON eval_summaries
        FOR EACH ROW EXECUTE FUNCTION public.check_eval_result_open()
        """)
    for function in (
        "check_eval_output_publication",
        "discard_settled_eval_outputs",
        "check_eval_result_open",
    ):
        op.execute(f"REVOKE EXECUTE ON FUNCTION public.{function}() FROM PUBLIC")
    # The summary commits only with one row per case and evaluator.
    op.execute("""
        CREATE FUNCTION public.check_eval_summary_complete() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog AS $$
        DECLARE
            evaluators integer;
            total bigint;
            matching bigint;
        BEGIN
            SELECT jsonb_array_length(runs.evaluators) INTO evaluators
            FROM public.eval_runs AS runs
            WHERE runs.project_id = NEW.project_id AND runs.id = NEW.run_id;
            SELECT count(*), count(*) FILTER (
                WHERE position <= NEW.case_count AND evaluator_index < evaluators
            ) INTO total, matching
            FROM public.eval_results
            WHERE project_id = NEW.project_id AND run_id = NEW.run_id;
            IF evaluators IS NULL OR total <> matching
                OR matching <> NEW.case_count * evaluators THEN
                RAISE EXCEPTION 'incomplete eval results' USING ERRCODE = '23514';
            END IF;
            RETURN NULL;
        END;
        $$
        """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER check_eval_summary_complete
        AFTER INSERT ON eval_summaries DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION public.check_eval_summary_complete()
        """)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS discard_settled_eval_outputs ON public.jobs")
    op.execute("DROP FUNCTION IF EXISTS public.discard_settled_eval_outputs()")
    op.drop_table("eval_summaries")
    op.drop_table("eval_results")
    op.drop_table("eval_run_outputs")
    op.drop_table("eval_runs")
    op.execute("DROP FUNCTION public.check_eval_summary_complete()")
    op.execute("DROP FUNCTION public.check_eval_result_open()")
    op.execute("DROP FUNCTION public.check_eval_output_publication()")
    op.drop_index("ix_jobs_evaluation_run", table_name="jobs")
