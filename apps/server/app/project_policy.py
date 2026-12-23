"""Schema-owner operations for project metadata and outbound policy."""

from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Project, ProjectJobBudget
from app.ingest.search_text import lock_search_project

MAX_LIMIT_CENTS = (1 << 63) - 1


class ProjectPolicyError(Exception):
    """A project policy change refused with a safe operator message."""


def _display(value: str) -> str:
    return "".join(char if char.isprintable() else " " for char in value)


async def list_projects(db: AsyncSession) -> list[str]:
    rows = await db.execute(
        sa.select(
            Project.id,
            Project.name,
            Project.search_text_enabled,
            Project.encryption_state,
            Project.replay_enabled,
            Project.judge_model,
            ProjectJobBudget.currency,
            ProjectJobBudget.limit_units,
            ProjectJobBudget.held_units,
            ProjectJobBudget.spent_units,
        )
        .outerjoin(ProjectJobBudget, ProjectJobBudget.project_id == Project.id)
        .order_by(Project.name, Project.id)
    )
    lines = [
        (
            "Project ID\tName\tSearch\tEncryption\tReplay\tJudge model\t"
            "Budget (currency and minor units: limit / reserved / spent)"
        )
    ]
    for (
        project_id,
        name,
        search,
        encryption,
        replay,
        model,
        currency,
        limit,
        held,
        spent,
    ) in rows:
        budget = (
            "unset" if currency is None else f"{currency} {limit} / {held} / {spent}"
        )
        lines.append(
            f"{project_id}\t{_display(name)}\t{'on' if search else 'off'}\t"
            f"{encryption or 'off'}\t{'on' if replay else 'off'}\t"
            f"{_display(model) if model else 'off'}\t{budget}"
        )
    return lines


async def _locked_project(db: AsyncSession, project_id: UUID) -> Project:
    # Take the exclusive policy lock before touching the budget, in the same
    # order as job transactions. A previously committed send can still finish.
    await lock_search_project(db, project_id, shared=False)
    project = await db.get(Project, project_id)
    if project is None:
        raise ProjectPolicyError("No such project")
    return project


def _require_usd(budget: ProjectJobBudget) -> None:
    if budget.currency != "USD":
        raise ProjectPolicyError("The existing project budget currency is not USD")


async def _require_budget(db: AsyncSession, project_id: UUID) -> None:
    budget = await db.get(ProjectJobBudget, project_id)
    if budget is None:
        raise ProjectPolicyError("Set a USD project budget with set-budget first")
    _require_usd(budget)


async def set_budget(
    db: AsyncSession, project_id: UUID, limit_cents: int, *, confirmed: bool = False
) -> None:
    if not 0 <= limit_cents <= MAX_LIMIT_CENTS:
        raise ProjectPolicyError("Budget limit is outside the supported range")
    project = await _locked_project(db, project_id)
    budget = await db.get(ProjectJobBudget, project_id, with_for_update=True)
    if budget is None:
        db.add(
            ProjectJobBudget(
                project_id=project_id, currency="USD", limit_units=limit_cents
            )
        )
    else:
        _require_usd(budget)
        if limit_cents < budget.held_units + budget.spent_units:
            raise ProjectPolicyError("Budget limit is below reserved plus spent cents")
        outbound = project.replay_enabled or project.judge_model is not None
        if limit_cents > budget.limit_units and outbound and not confirmed:
            raise ProjectPolicyError(
                f"This raises the limit from {budget.limit_units} to {limit_cents} USD "
                "cents while replay or judging is on. Use --apply to confirm"
            )
        budget.limit_units = limit_cents


async def set_replay(db: AsyncSession, project_id: UUID, enabled: bool) -> None:
    project = await _locked_project(db, project_id)
    if enabled:
        if project.encryption_state is not None:
            raise ProjectPolicyError("Replay is unavailable for encrypted projects")
        if not project.search_text_enabled:
            raise ProjectPolicyError("Enable project text search with set-search first")
        await _require_budget(db, project_id)
    project.replay_enabled = enabled


async def set_judge(db: AsyncSession, project_id: UUID, model: str | None) -> None:
    project = await _locked_project(db, project_id)
    if model is not None:
        # Only captured cases require search. Manual cases can be judged in
        # projects without search, including projects with capture encryption.
        await _require_budget(db, project_id)
    project.judge_model = model
