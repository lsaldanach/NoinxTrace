"""FastAPI application factory.

``create_app`` reads and validates every server-owned setting before it returns,
so a bad pepper, origin list or cookie setting stops the process at startup.
Run it with an ASGI server factory, for example ``app.main:create_app``.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.api import health
from app.api.http import (
    ContractTrustedHostMiddleware,
    RequestContextMiddleware,
    UnhandledErrorMiddleware,
    install_error_handlers,
)
from app.api.v1 import (
    datasets,
    eval_runs,
    ingest,
    ingest_keys,
    metrics,
    otlp,
    playground,
    projects,
    search,
    sessions,
    traces,
)
from app.api.v1.deps import AppContext
from app.core.ingest_keys import (
    IngestKeyService,
    Peppers,
    load_peppers,
    load_rotation_overlap,
)
from app.core.passwords import PasswordService
from app.core.sessions import SessionService
from app.core.settings import AuthSettings, load_auth_settings
from app.db.session import create_database_engine, create_session_factory
from app.evaluation.runner import EvalRunner
from app.provider_gateway import Gateway, load_gateway
from app.read.limits import KeyedLimiter, ProjectReadLimiter


def create_app(
    *,
    settings: AuthSettings | None = None,
    peppers: Peppers | None = None,
    engine: AsyncEngine | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    replay_gateway: Gateway | None = None,
    evaluation_autostart: bool = True,
) -> FastAPI:
    """Build the application. Arguments exist for tests; production reads the environment."""
    settings = settings or load_auth_settings()
    peppers = peppers or load_peppers()
    replay_gateway = replay_gateway if replay_gateway is not None else load_gateway()
    owned_engine = None
    if session_factory is None:
        owned_engine = engine or create_database_engine()
        session_factory = create_session_factory(owned_engine)

    passwords = PasswordService(settings.passwords)
    context = AppContext(
        settings=settings,
        peppers=peppers,
        session_factory=session_factory,
        passwords=passwords,
        sessions=SessionService(settings, passwords, session_factory),
        ingest_keys=IngestKeyService(peppers, rotation_overlap=load_rotation_overlap()),
    )

    eval_runner = EvalRunner(session_factory) if evaluation_autostart else None

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            if eval_runner is not None:
                await eval_runner.aclose()
            if owned_engine is not None:
                await owned_engine.dispose()

    # The interactive docs and schema stay off: nothing here is public.
    app = FastAPI(
        title="NoinxTrace",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.context = context
    app.state.replay_gateway = replay_gateway
    app.state.replay_slots = asyncio.Semaphore(4)
    # One operator in one project cannot hold every preview or dispatch slot.
    app.state.replay_preview_limiter = KeyedLimiter(2)
    app.state.replay_dispatch_limiter = KeyedLimiter(2)
    # Regression runs: one operator in one project holds at most two submissions.
    app.state.eval_submit_limiter = KeyedLimiter(2)
    app.state.eval_runner = eval_runner
    app.state.read_limiter = ProjectReadLimiter(settings.read_limits.search_per_project)
    # The last middleware added is the outermost. The request context stamps every
    # response, including the 500 and the host rejection built inside it.
    app.add_middleware(UnhandledErrorMiddleware)
    app.add_middleware(
        ContractTrustedHostMiddleware, allowed_hosts=sorted(settings.trusted_hosts)
    )
    app.add_middleware(RequestContextMiddleware)
    install_error_handlers(app)
    app.include_router(sessions.router)
    app.include_router(projects.router)
    app.include_router(ingest_keys.router)
    app.include_router(ingest.router)
    app.include_router(search.router)
    app.include_router(traces.router)
    app.include_router(metrics.router)
    app.include_router(datasets.router)
    app.include_router(eval_runs.router)
    app.include_router(playground.router)
    health.install(app)
    if settings.otlp_enabled:
        app.include_router(otlp.router)
    return app
