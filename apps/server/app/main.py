"""FastAPI application factory.

``create_app`` reads and validates every server-owned setting before it returns,
so a bad pepper, origin list or cookie setting stops the process at startup.
Run it with an ASGI server factory, for example ``app.main:create_app``.
"""

import logging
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
    deletions,
    eval_runs,
    ingest,
    ingest_keys,
    judge,
    metrics,
    otlp,
    playground,
    projects,
    search,
    sessions,
    traces,
)
from app.api.v1.deps import AppContext
from app.core.crypto import load_keyring
from app.core.ingest_keys import (
    IngestKeyService,
    Peppers,
    load_peppers,
    load_rotation_overlap,
)
from app.core.passwords import PasswordService
from app.core.sessions import SessionService
from app.core.settings import AuthSettings, load_auth_settings
from app.db.session import (
    admission_pool,
    create_database_engine,
    create_session_factory,
)
from app.evaluation.runner import EvalRunner
from app.provider_gateway import Gateway, load_gateway


def enable_event_log(name: str = "noinxtrace") -> None:
    """Send security events to stderr unless the process already set up logging.

    Uvicorn configures only its own loggers, so without this Python drops every
    login and key event below WARNING.
    """
    events = logging.getLogger(name)
    if events.level == logging.NOTSET:
        events.setLevel(logging.INFO)
    if not events.hasHandlers():
        handler = logging.StreamHandler()
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
        )
        events.addHandler(handler)


def create_app(
    *,
    settings: AuthSettings | None = None,
    peppers: Peppers | None = None,
    engine: AsyncEngine | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    replay_gateway: Gateway | None = None,
    evaluation_autostart: bool | None = None,
) -> FastAPI:
    """Build the application. Arguments exist for tests; production reads the environment."""
    enable_event_log()
    settings = settings or load_auth_settings()
    peppers = peppers or load_peppers()
    replay_gateway = replay_gateway if replay_gateway is not None else load_gateway()
    owned_engine = None
    admission_engine = None
    if session_factory is None:
        owned_engine = engine or create_database_engine()
        admission_engine = (
            None
            if engine is not None
            else create_database_engine(
                application_name="noinxtrace-admission",
                pool_options=admission_pool(settings.ingest_limits.max_in_flight),
            )
        )
        session_factory = create_session_factory(owned_engine)

    passwords = PasswordService(settings.passwords)
    context = AppContext(
        settings=settings,
        peppers=peppers,
        session_factory=session_factory,
        passwords=passwords,
        sessions=SessionService(settings, passwords, session_factory),
        ingest_keys=IngestKeyService(peppers, rotation_overlap=load_rotation_overlap()),
        # Optional: only encrypted projects need it, and they fail closed without.
        keyring=load_keyring(),
    )

    if evaluation_autostart is None:
        evaluation_autostart = settings.evaluation_autostart
    eval_runner = EvalRunner(session_factory) if evaluation_autostart else None

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if eval_runner is not None:
            eval_runner.start_recovery()
        try:
            yield
        finally:
            if eval_runner is not None:
                await eval_runner.aclose()
            if admission_engine is not None:
                await admission_engine.dispose()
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
    # A slot that outlives several queries holds a connection of its own pool, so
    # requests holding slots can never starve the pool their queries need.
    app.state.admission_sessions = (
        create_session_factory(admission_engine)
        if admission_engine is not None
        else session_factory
    )
    app.state.eval_runner = eval_runner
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
    app.include_router(deletions.router)
    app.include_router(metrics.router)
    app.include_router(datasets.router)
    app.include_router(eval_runs.router)
    app.include_router(judge.router)
    app.include_router(playground.router)
    health.install(app)
    if settings.otlp_enabled:
        app.include_router(otlp.router)
    return app
