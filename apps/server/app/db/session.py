import logging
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
from app.db.admission import EVAL_SUBMIT_SLOTS, PREVIEW_SLOTS
from app.db.errors import DatabaseUnavailable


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


# Admission connections kept beyond the ingest slots. The other holders have
# deployment-wide caps that add up to this, so they cannot use up ingest's part.
ADMISSION_HEADROOM = EVAL_SUBMIT_SLOTS + PREVIEW_SLOTS
ADMISSION_IDLE = 16


def admission_pool(ingest_slots: int) -> dict[str, int]:
    """Size the slot pool so it never refuses what the ingest limit admits."""
    total = ingest_slots + ADMISSION_HEADROOM
    idle = min(ADMISSION_IDLE, total)
    return {"pool_size": idle, "max_overflow": total - idle, "pool_timeout": 1}


logger = logging.getLogger("noinxtrace")


class _PoolLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                type(arg).__name__ if isinstance(arg, BaseException) else arg
                for arg in record.args
            )
        if record.exc_info is not None:
            error_type = record.exc_info[0]
            if error_type is not None:
                record.msg = f"{record.getMessage()} type={error_type.__name__}"
                record.args = ()
            record.exc_info = None
            record.exc_text = None
        return True


_pool_log_filter = _PoolLogFilter()


class DatabasePool(MetricsPool):
    """Name a failure to obtain a connection as a database outage."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        pool_logger = self.logger
        if not isinstance(pool_logger, logging.Logger):
            pool_logger = pool_logger.logger
        pool_logger.addFilter(_pool_log_filter)

    def connect(self):
        try:
            return super().connect()
        except OSError as error:
            # The type tells a TLS certificate failure from a refused connection.
            # The text can name hosts, so it is never logged.
            logger.warning("database connection failed type=%s", type(error).__name__)
            raise DatabaseUnavailable("no database connection") from None
        except Exception as error:
            # A database closed to connections says 55000, which after connecting
            # would be a defect.
            if getattr(error, "sqlstate", None) != "55000":
                raise
            raise DatabaseUnavailable("no database connection") from None


def create_database_engine(
    *,
    application_name: str = "noinxtrace-api",
    pool_options: dict[str, int] | None = None,
) -> AsyncEngine:
    return create_async_engine(
        database_url(),
        hide_parameters=True,
        poolclass=DatabasePool,
        connect_args={"server_settings": {"application_name": application_name}},
        **(pool_options or {}),
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)
