"""Poll PostgreSQL and run offline evaluations in a process with no HTTP listener."""

import asyncio
import logging
import signal

from sqlalchemy.exc import SQLAlchemyError

from app.db.session import create_database_engine, create_session_factory
from app.evaluation.runner import PROJECT_PAGE, EvalRunner, runnable_projects

logger = logging.getLogger("noinxtrace.evaluation")
POLL_SECONDS = 1


async def _serve() -> None:
    # Runs execute one at a time, so two connections are enough.
    engine = create_database_engine(
        application_name="noinxtrace-runner",
        pool_options={"pool_size": 2, "max_overflow": 0},
    )
    sessions = create_session_factory(engine)
    runner = EvalRunner(sessions)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    previous = signal.signal(
        signal.SIGTERM, lambda *_: loop.call_soon_threadsafe(stop.set)
    )
    after = None
    try:
        while not stop.is_set():
            try:
                projects = await runnable_projects(sessions, after)
                for project_id in projects:
                    if stop.is_set():
                        break
                    try:
                        await runner.run_next(project_id)
                    except (OSError, SQLAlchemyError) as error:
                        logger.error(
                            "evaluation claim failed type=%s", type(error).__name__
                        )
                after = projects[-1] if len(projects) == PROJECT_PAGE else None
            except (OSError, SQLAlchemyError) as error:
                logger.error("evaluation poll failed type=%s", type(error).__name__)
            if after is None:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=POLL_SECONDS)
                except TimeoutError:
                    pass
    finally:
        signal.signal(signal.SIGTERM, previous)
        await runner.aclose()
        await engine.dispose()


if __name__ == "__main__":
    try:
        asyncio.run(_serve())
    except KeyboardInterrupt:
        pass
