"""The offline regression command and its exit statuses."""

import argparse
import asyncio
import json
import sys
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError

from app.db.session import create_database_engine, create_session_factory
from app.evaluation import runs
from app.evaluation.runner import EvalRunner

PASSED = 0
REGRESSED = 10
INFRASTRUCTURE_ERROR = 20
CANCELLED = 30
PENDING = 40

_OUTCOMES = {
    "passed": PASSED,
    "regressed": REGRESSED,
    "infrastructure_error": INFRASTRUCTURE_ERROR,
    "cancelled": CANCELLED,
}


def add_regress_command(commands) -> None:
    command = commands.add_parser(
        "regress",
        help="run a queued regression run offline and report it by exit status",
    )
    command.add_argument("--project-id", required=True)
    command.add_argument("--run-id", required=True)


def _uuid(value: str, name: str) -> UUID:
    try:
        parsed = UUID(value)
    except ValueError:
        raise ValueError(f"The {name} is not a UUID") from None
    if value != str(parsed):
        raise ValueError(f"The {name} is not a canonical UUID")
    return parsed


async def _regress(project_id: UUID, run_id: UUID) -> dict | None:
    engine = create_database_engine()
    sessions = create_session_factory(engine)
    runner = EvalRunner(sessions)
    try:
        async with sessions() as db, db.begin():
            if await runs.find_job(db, project_id, run_id) is None:
                return None
        # Other workers may hold the claim. Draining runs whatever is runnable.
        await runner.drain(project_id)
        async with sessions() as db, db.begin():
            return await runs.read_run(db, project_id, run_id, after=0, limit=50)
    finally:
        await runner.aclose()
        await engine.dispose()


def run_regress(args: argparse.Namespace) -> int:
    try:
        project_id = _uuid(args.project_id, "project ID")
        run_id = _uuid(args.run_id, "run ID")
        status = asyncio.run(_regress(project_id, run_id))
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except (OSError, SQLAlchemyError) as error:
        # Only the type: driver messages can include connection details.
        print(f"error: database unavailable ({type(error).__name__})", file=sys.stderr)
        return INFRASTRUCTURE_ERROR
    except Exception:  # noqa: BLE001
        print("error: regression run failed", file=sys.stderr)
        return INFRASTRUCTURE_ERROR
    if status is None:
        print("error: No such run", file=sys.stderr)
        return 1
    code = _OUTCOMES.get(status["outcome"], PENDING)
    print(
        json.dumps(
            {
                "eval_run_id": status["eval_run_id"],
                "state": status["state"],
                "outcome": status["outcome"],
                "thresholds": status["thresholds"],
                "baseline_run_id": status["baseline_run_id"],
                "baseline_thresholds": status["baseline_thresholds"],
                "baseline_failed_cases": status["baseline_failed_cases"],
                "counts": status["counts"],
                "reasons": status["reasons"],
                "expected_cases": status["expected_cases"],
                "exit_status": code,
            },
            separators=(",", ":"),
        )
    )
    return code
