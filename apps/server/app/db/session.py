import os

from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.metrics import MetricsPool


def database_url() -> URL:
    value = os.environ.get("NOINXTRACE_DATABASE_URL")
    if not value:
        raise RuntimeError(
            "Set NOINXTRACE_DATABASE_URL before configuring the database"
        )
    try:
        url = make_url(value)
    except (ArgumentError, ValueError):
        raise RuntimeError("NOINXTRACE_DATABASE_URL is invalid") from None
    if url.drivername != "postgresql+asyncpg":
        raise RuntimeError("NOINXTRACE_DATABASE_URL must use postgresql+asyncpg")
    return url


def create_database_engine() -> AsyncEngine:
    return create_async_engine(
        database_url(), hide_parameters=True, poolclass=MetricsPool
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)
