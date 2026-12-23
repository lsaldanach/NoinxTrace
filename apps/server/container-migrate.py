"""Run the local Compose schema upgrade and apply the runtime grants as owner."""

import asyncio
from pathlib import Path

from alembic import command
from alembic.config import Config

from app.db.session import create_database_engine

# See app/db/README.md. The readiness probe also reads the Alembic revision.
GRANTS = (
    "REVOKE CREATE ON SCHEMA public FROM PUBLIC",
    "GRANT USAGE ON SCHEMA public TO noinxtrace_runtime",
    "GRANT SELECT ON public.alembic_version TO noinxtrace_runtime",
    "GRANT SELECT, INSERT, UPDATE ON public.traces TO noinxtrace_runtime",
    "GRANT SELECT, INSERT ON public.spans TO noinxtrace_runtime",
    "GRANT SELECT ON public.prices TO noinxtrace_runtime",
    "GRANT SELECT, INSERT ON public.usage_estimates TO noinxtrace_runtime",
    # Grant opt-in search access when its migration is installed.
    """
    DO $search_grants$
    BEGIN
        IF to_regclass('public.span_search_text') IS NOT NULL THEN
            GRANT SELECT, INSERT ON public.span_search_text TO noinxtrace_runtime;
        END IF;
    END;
    $search_grants$;
    """,
    # All four dataset tables are created together by 0008_datasets.
    """
    DO $dataset_grants$
    BEGIN
        IF to_regclass('public.dataset_revisions') IS NOT NULL THEN
            GRANT SELECT, INSERT ON public.datasets, public.dataset_cases,
                public.dataset_capture_content TO noinxtrace_runtime;
            GRANT SELECT ON public.dataset_revisions TO noinxtrace_runtime;
            GRANT INSERT (id, project_id, dataset_id, version, case_count)
                ON public.dataset_revisions TO noinxtrace_runtime;
        END IF;
    END;
    $dataset_grants$;
    """,
    """
    DO $replay_grants$
    BEGIN
        IF to_regclass('public.replay_results') IS NOT NULL THEN
            GRANT SELECT, INSERT ON public.replay_results, public.jobs TO noinxtrace_runtime;
            GRANT UPDATE (state, lease_version, lease_until, dispatched_at, actual_units, result_id)
                ON public.jobs TO noinxtrace_runtime;
            GRANT SELECT, UPDATE (held_units, spent_units)
                ON public.project_job_budgets TO noinxtrace_runtime;
        END IF;
    END;
    $replay_grants$;
    """,
    # Regression runs are append-only. The publication transaction ID stays
    # server-assigned, and no runtime privilege updates or deletes a run.
    """
    DO $eval_grants$
    BEGIN
        IF to_regclass('public.eval_summaries') IS NOT NULL THEN
            GRANT SELECT, INSERT ON public.eval_results,
                public.eval_summaries TO noinxtrace_runtime;
            GRANT SELECT ON public.eval_run_outputs TO noinxtrace_runtime;
            GRANT INSERT (project_id, run_id, position, output)
                ON public.eval_run_outputs TO noinxtrace_runtime;
            GRANT SELECT ON public.eval_runs TO noinxtrace_runtime;
            GRANT INSERT (project_id, id, revision_id, case_count, actor_id, label,
                engine_version, evaluators, evaluator_digest, candidate_digest,
                min_pass_bp, max_regressions, baseline_run_id)
                ON public.eval_runs TO noinxtrace_runtime;
        END IF;
    END;
    $eval_grants$;
    """,
    # A restore without the dumped privileges recreates functions executable by
    # PUBLIC, so the revocations of the migrations are repeated here.
    "REVOKE EXECUTE ON FUNCTION public.check_eval_output_publication() FROM PUBLIC",
    "REVOKE EXECUTE ON FUNCTION public.discard_settled_eval_outputs() FROM PUBLIC",
    "REVOKE EXECUTE ON FUNCTION public.check_eval_result_open() FROM PUBLIC",
    "REVOKE EXECUTE ON FUNCTION public.check_project_key_uses() FROM PUBLIC",
    "REVOKE ALL ON FUNCTION public.request_trace_deletion(uuid, uuid, uuid) FROM PUBLIC",
    "GRANT SELECT (project_id, trace_id, completed_at) ON public.trace_deletions TO noinxtrace_runtime",
    "GRANT SELECT (project_id, span_id) ON public.deleted_spans TO noinxtrace_runtime",
    "GRANT EXECUTE ON FUNCTION public.request_trace_deletion(uuid, uuid, uuid) TO noinxtrace_runtime",
    # Judgements are append-only. The server assigns the creation time.
    """
    DO $judge_grants$
    BEGIN
        IF to_regclass('public.eval_judgements') IS NOT NULL THEN
            GRANT SELECT ON public.eval_judgements TO noinxtrace_runtime;
            GRANT INSERT (project_id, job_id, run_id, position, rubric_version,
                judge_version, provider, model, price_id, input_tokens,
                output_tokens, verdict, score, uncertainty)
                ON public.eval_judgements TO noinxtrace_runtime;
        END IF;
    END;
    $judge_grants$;
    """,
    # The runtime reads wrapped keys and counts their uses, and cannot create,
    # replace or delete one.
    """
    DO $key_grants$
    BEGIN
        IF to_regclass('public.project_keys') IS NOT NULL THEN
            GRANT SELECT, UPDATE (uses) ON public.project_keys TO noinxtrace_runtime;
        END IF;
    END;
    $key_grants$;
    """,
    "GRANT SELECT, INSERT, UPDATE ON public.ingest_keys TO noinxtrace_runtime",
    "GRANT SELECT, INSERT, UPDATE (units, refilled_at) ON public.ingest_quota_buckets TO noinxtrace_runtime",
    "GRANT SELECT ON public.projects, public.principals, public.memberships TO noinxtrace_runtime",
    "GRANT UPDATE (password_hash) ON public.principals TO noinxtrace_runtime",
    "GRANT SELECT, INSERT, UPDATE, DELETE ON public.sessions TO noinxtrace_runtime",
    "GRANT SELECT, INSERT, UPDATE, DELETE ON public.auth_throttles TO noinxtrace_runtime",
)


async def apply_grants() -> None:
    engine = create_database_engine()
    try:
        async with engine.begin() as connection:
            for statement in GRANTS:
                await connection.exec_driver_sql(statement)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    command.upgrade(Config("alembic.ini"), "head")
    asyncio.run(apply_grants())
    Path("/tmp/migration-complete").touch()  # noqa: S108 (container tmpfs)
