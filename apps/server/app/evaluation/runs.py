"""Authorize, freeze and read regression runs.

A run freezes the dataset revision, candidate digest, evaluator settings,
thresholds and an explicit baseline. Candidate outputs are temporary.
The run is written in the same transaction as its queued job, so a run
never exists without work and work never exists without a run. The job's grant
ID is the run ID, which the worker's authorization callback reads live.
"""

from dataclasses import dataclass
from hashlib import sha256
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    DatasetRevision,
    EvalResult,
    EvalRun,
    EvalRunOutput,
    EvalSummary,
    Job,
)
from app.evaluation.compare import (
    candidate_digest,
    canonical,
    case_outcomes,
    evaluator_digest,
    normalize_evaluators,
)
from app.evaluation.validation import RunRequest
from app.evaluators import ENGINE_VERSION
from app.jobs.service import JobIntent
from app.lifecycle_scope import revision_is_clean
from app.read.cursors import Position, utc_text

MAX_ACTIVE_PER_ACTOR = 3
MAX_ACTIVE_PER_PROJECT = 6
MAX_RUNS_PER_PROJECT = 1000
MAX_RUNS_PER_ACTOR = 100


class InvalidRun(Exception):
    """The request is well formed but cannot describe a run."""


class BaselineUnavailable(Exception):
    """The baseline is missing, foreign, not passing or measured differently."""


class RunQuotaExceeded(Exception):
    """The actor or project already has its share of runs."""


@dataclass(frozen=True, slots=True)
class Prepared:
    run_id: UUID
    intent: JobIntent
    request: RunRequest
    evaluators: list[dict[str, object]]
    evaluator_digest: bytes
    candidate_digest: bytes
    outputs: dict[int, object]


def run_id_for(actor_id: UUID, key: str) -> UUID:
    """Derive the run ID from the actor and idempotency key.

    A repeated request reaches the same run, and one actor's key cannot collide
    with another's.
    """
    digest = sha256(b"eval-run-v1:" + actor_id.bytes + key.encode("ascii")).digest()
    return UUID(bytes=digest[:16], version=4)


def prepare(
    project_id: UUID, actor_id: UUID, key: str, request: RunRequest, currency: str
) -> Prepared:
    try:
        evaluators = normalize_evaluators(request.evaluators)
    except ValueError:
        raise InvalidRun from None
    outputs = {item.position: item.output for item in request.candidate.outputs}
    evaluators_hash = evaluator_digest(evaluators)
    outputs_hash = candidate_digest(outputs)
    run_id = run_id_for(actor_id, key)
    request_digest = sha256(
        canonical(
            [
                "eval-run-v1",
                str(project_id),
                str(request.dataset_id),
                str(request.revision_id),
                request.candidate.label,
                outputs_hash.hex(),
                evaluators_hash.hex(),
                None
                if request.baseline_run_id is None
                else str(request.baseline_run_id),
                request.thresholds.min_pass_bp,
                request.thresholds.max_regressions,
            ]
        )
    ).digest()
    intent = JobIntent(
        project_id,
        actor_id,
        "evaluation",
        request.revision_id,
        run_id,
        request_digest,
        currency,
        0,
    )
    return Prepared(
        run_id, intent, request, evaluators, evaluators_hash, outputs_hash, outputs
    )


def submission_authorizer(prepared: Prepared):
    """Build the callback that freezes the run inside the job transaction."""
    request, intent = prepared.request, prepared.intent

    async def authorize(db: AsyncSession, _: JobIntent) -> bool:
        await db.execute(sa.text("SET LOCAL statement_timeout = '5s'"))
        project_id = intent.project_id
        if not await db.scalar(
            sa.select(revision_is_clean(project_id, request.revision_id))
        ):
            return False
        if await db.scalar(
            sa.select(EvalRun.id).where(
                EvalRun.project_id == project_id, EvalRun.id == prepared.run_id
            )
        ):
            # A repeat. The job service compares the request digest.
            return True
        case_count = await db.scalar(
            sa.select(DatasetRevision.case_count).where(
                DatasetRevision.project_id == project_id,
                DatasetRevision.id == request.revision_id,
                DatasetRevision.dataset_id == request.dataset_id,
            )
        )
        if case_count is None:
            return False
        if any(position > case_count for position in prepared.outputs):
            raise InvalidRun
        if request.baseline_run_id is not None and not await db.scalar(
            sa.select(EvalRun.id)
            .join(
                EvalSummary,
                sa.and_(
                    EvalSummary.project_id == EvalRun.project_id,
                    EvalSummary.run_id == EvalRun.id,
                ),
            )
            .where(
                EvalRun.project_id == project_id,
                EvalRun.id == request.baseline_run_id,
                EvalRun.revision_id == request.revision_id,
                EvalRun.evaluator_digest == prepared.evaluator_digest,
                EvalSummary.outcome == "passed",
            )
        ):
            raise BaselineUnavailable
        active = Job.state.in_(("queued", "leased"))
        per_project, per_actor = (
            await db.execute(
                sa.select(
                    sa.func.count().filter(active),
                    sa.func.count().filter(active, Job.actor_id == intent.actor_id),
                ).where(Job.project_id == project_id, Job.operation == "evaluation")
            )
        ).one()
        stored, actor_stored = (
            await db.execute(
                sa.select(
                    sa.func.count(),
                    sa.func.count().filter(EvalRun.actor_id == intent.actor_id),
                ).where(EvalRun.project_id == project_id)
            )
        ).one()
        if (
            per_project >= MAX_ACTIVE_PER_PROJECT
            or per_actor >= MAX_ACTIVE_PER_ACTOR
            or stored >= MAX_RUNS_PER_PROJECT
            or actor_stored >= MAX_RUNS_PER_ACTOR
        ):
            raise RunQuotaExceeded
        db.add(
            EvalRun(
                project_id=project_id,
                id=prepared.run_id,
                revision_id=request.revision_id,
                case_count=case_count,
                actor_id=intent.actor_id,
                label=request.candidate.label,
                engine_version=ENGINE_VERSION,
                evaluators=prepared.evaluators,
                evaluator_digest=prepared.evaluator_digest,
                candidate_digest=prepared.candidate_digest,
                min_pass_bp=request.thresholds.min_pass_bp,
                max_regressions=request.thresholds.max_regressions,
                baseline_run_id=request.baseline_run_id,
            )
        )
        await db.flush()
        if prepared.outputs:
            await db.execute(
                sa.insert(EvalRunOutput.__table__),
                [
                    {
                        "project_id": project_id,
                        "run_id": prepared.run_id,
                        "position": position,
                        "output": sa.JSON.NULL if output is None else output,
                    }
                    for position, output in sorted(prepared.outputs.items())
                ],
            )
        return True

    return authorize


async def worker_authorize(db: AsyncSession, intent: JobIntent) -> bool:
    """Check at claim time that the frozen run still matches its job."""
    if intent.operation != "evaluation":
        return False
    return bool(
        await db.scalar(
            sa.select(
                sa.select(EvalRun.id)
                .where(
                    EvalRun.project_id == intent.project_id,
                    EvalRun.id == intent.grant_id,
                    EvalRun.actor_id == intent.actor_id,
                    EvalRun.revision_id == intent.source_id,
                    revision_is_clean(EvalRun.project_id, EvalRun.revision_id),
                )
                .exists()
            )
        )
    )


async def find_job(db: AsyncSession, project_id: UUID, run_id: UUID) -> Job | None:
    return await db.scalar(
        sa.select(Job).where(
            Job.project_id == project_id,
            Job.operation == "evaluation",
            Job.grant_id == run_id,
        )
    )


_STATES = {
    "queued": "queued",
    "leased": "running",
    "succeeded": "completed",
    "failed": "error",
    "cancelled": "cancelled",
}


def _verdict(job_state: str, summary: EvalSummary | None) -> tuple[str, str | None]:
    state = _STATES.get(job_state, "error")
    if state == "completed" and summary is None:
        state = "error"
    outcome = {
        "completed": summary.outcome if summary else None,
        "error": "infrastructure_error",
        "cancelled": "cancelled",
    }.get(state)
    return state, outcome


def _counts(summary: EvalSummary) -> dict[str, int]:
    return {
        "pass": summary.pass_count,
        "fail": summary.fail_count,
        "error": summary.error_count,
        "skipped": summary.skipped_count,
        "regressed": summary.regressed_count,
    }


async def list_runs(
    db: AsyncSession, project_id: UUID, after: Position | None, limit: int
) -> tuple[list[dict], Position | None]:
    """Return one newest-first page of run summaries and where the next starts.

    A run that read_run would not return is not listed.
    """
    query = (
        sa.select(EvalRun, DatasetRevision.dataset_id, EvalSummary, Job.state)
        .join(
            DatasetRevision,
            sa.and_(
                DatasetRevision.project_id == EvalRun.project_id,
                DatasetRevision.id == EvalRun.revision_id,
            ),
        )
        .join(
            Job,
            sa.and_(
                Job.project_id == EvalRun.project_id,
                Job.operation == "evaluation",
                Job.grant_id == EvalRun.id,
            ),
        )
        .outerjoin(
            EvalSummary,
            sa.and_(
                EvalSummary.project_id == EvalRun.project_id,
                EvalSummary.run_id == EvalRun.id,
            ),
        )
        .where(
            EvalRun.project_id == project_id,
            revision_is_clean(EvalRun.project_id, EvalRun.revision_id),
        )
        .order_by(EvalRun.created_at.desc(), EvalRun.id.desc())
        .limit(limit + 1)
    )
    if after is not None:
        query = query.where(
            sa.tuple_(EvalRun.created_at, EvalRun.id)
            < sa.tuple_(after.started_at, after.id)
        )
    rows = (await db.execute(query)).all()
    page = rows[:limit]
    items = []
    for run, dataset_id, summary, job_state in page:
        state, outcome = _verdict(job_state, summary)
        items.append(
            {
                "eval_run_id": str(run.id),
                "dataset_id": str(dataset_id),
                "revision_id": str(run.revision_id),
                "label": run.label,
                "created_at": utc_text(run.created_at),
                "state": state,
                "outcome": outcome,
                "expected_cases": run.case_count,
                "counts": _counts(summary) if state == "completed" else None,
                "baseline_run_id": None
                if run.baseline_run_id is None
                else str(run.baseline_run_id),
            }
        )
    last = None
    if len(rows) > limit:
        last = Position(page[-1][0].created_at, page[-1][0].id)
    return items, last


async def _outcomes(
    db: AsyncSession, project_id: UUID, run_id: UUID, low: int, high: int
) -> dict[int, str]:
    rows = await db.execute(
        sa.select(EvalResult.position, EvalResult.status).where(
            EvalResult.project_id == project_id,
            EvalResult.run_id == run_id,
            EvalResult.position > low,
            EvalResult.position <= high,
        )
    )
    return case_outcomes((position, status) for position, status in rows)


async def read_run(
    db: AsyncSession, project_id: UUID, run_id: UUID, *, after: int, limit: int
) -> dict | None:
    """Return the run, its verdict and one page of per-case results.

    Values are statuses and codes only. No candidate output, dataset value or
    captured text appears here, so any project member may read it.
    """
    row = (
        await db.execute(
            sa.select(EvalRun, DatasetRevision.dataset_id, EvalSummary)
            .join(
                DatasetRevision,
                sa.and_(
                    DatasetRevision.project_id == EvalRun.project_id,
                    DatasetRevision.id == EvalRun.revision_id,
                ),
            )
            .outerjoin(
                EvalSummary,
                sa.and_(
                    EvalSummary.project_id == EvalRun.project_id,
                    EvalSummary.run_id == EvalRun.id,
                ),
            )
            .where(
                EvalRun.project_id == project_id,
                EvalRun.id == run_id,
                revision_is_clean(EvalRun.project_id, EvalRun.revision_id),
            )
        )
    ).one_or_none()
    job = await find_job(db, project_id, run_id)
    if row is None or job is None:
        return None
    run, dataset_id, summary = row
    state, outcome = _verdict(job.state, summary)
    baseline_thresholds = None
    baseline_failed_cases = None
    if run.baseline_run_id is not None:
        min_pass_bp, max_regressions, baseline_failed_cases = (
            await db.execute(
                sa.select(
                    EvalRun.min_pass_bp, EvalRun.max_regressions, EvalSummary.fail_count
                )
                .outerjoin(
                    EvalSummary,
                    sa.and_(
                        EvalSummary.project_id == EvalRun.project_id,
                        EvalSummary.run_id == EvalRun.id,
                    ),
                )
                .where(
                    EvalRun.project_id == project_id, EvalRun.id == run.baseline_run_id
                )
            )
        ).one()
        baseline_thresholds = {
            "min_pass_bp": min_pass_bp,
            "max_regressions": max_regressions,
        }
    payload: dict = {
        "eval_run_id": str(run.id),
        "dataset_id": str(dataset_id),
        "revision_id": str(run.revision_id),
        "label": run.label,
        "created_at": utc_text(run.created_at),
        "state": state,
        "outcome": outcome,
        "engine_version": run.engine_version,
        "evaluators": run.evaluators,
        "thresholds": {
            "min_pass_bp": run.min_pass_bp,
            "max_regressions": run.max_regressions,
        },
        "baseline_run_id": None
        if run.baseline_run_id is None
        else str(run.baseline_run_id),
        "baseline_thresholds": baseline_thresholds,
        "baseline_failed_cases": baseline_failed_cases,
        "expected_cases": run.case_count,
        "counts": None,
        "reasons": [],
        "cases": [],
        "next_after": None,
    }
    if summary is None:
        return payload
    payload["counts"] = _counts(summary)
    payload["reasons"] = list(summary.reasons)
    high = min(after + limit, run.case_count)
    candidate = await _outcomes(db, project_id, run_id, after, high)
    baseline = (
        await _outcomes(db, project_id, run.baseline_run_id, after, high)
        if run.baseline_run_id is not None
        else {}
    )
    detail = await db.execute(
        sa.select(EvalResult)
        .where(
            EvalResult.project_id == project_id,
            EvalResult.run_id == run_id,
            EvalResult.position > after,
            EvalResult.position <= high,
        )
        .order_by(EvalResult.position, EvalResult.evaluator_index)
    )
    cases: dict[int, dict] = {}
    for result in detail.scalars():
        case = cases.setdefault(
            result.position,
            {
                "position": result.position,
                "outcome": candidate[result.position],
                "baseline_outcome": baseline.get(result.position),
                "regressed": baseline.get(result.position) == "pass"
                and candidate[result.position] != "pass",
                "evaluations": [],
            },
        )
        case["evaluations"].append(
            {
                "evaluator_index": result.evaluator_index,
                "kind": result.kind,
                "version": result.version,
                "status": result.status,
                "code": result.code,
            }
        )
    payload["cases"] = [cases[position] for position in sorted(cases)]
    payload["next_after"] = high if high < run.case_count else None
    return payload
