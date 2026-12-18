import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import pool
from sqlalchemy.engine import make_url


@asynccontextmanager
async def connect(url, **options):
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(
        url, poolclass=pool.NullPool, hide_parameters=True, **options
    )
    try:
        async with engine.connect() as connection:
            yield connection
    finally:
        await engine.dispose()


@pytest.fixture(scope="session")
def test_server_url():
    value = os.environ.get("NOINXTRACE_TEST_DATABASE_URL")
    if not value:
        pytest.skip(
            "set NOINXTRACE_TEST_DATABASE_URL to run disposable PostgreSQL 16 tests"
        )
    url = make_url(value)
    if (
        url.drivername != "postgresql+asyncpg"
        or url.host not in {"127.0.0.1", "::1"}
        or url.query
    ):
        pytest.fail(
            "database tests require a postgresql+asyncpg loopback URL without query options"
        )
    return url


@pytest.fixture
def fresh_database(test_server_url, monkeypatch):
    database_name = f"noinxtrace_test_{uuid4().hex}"

    async def manage_database(create):
        async with connect(test_server_url, isolation_level="AUTOCOMMIT") as connection:
            if create:
                version = await connection.exec_driver_sql("SHOW server_version_num")
                assert 160000 <= int(version.scalar_one()) < 170000
                version_label = await connection.exec_driver_sql("SHOW server_version")
                print(f"PostgreSQL {version_label.scalar_one()}")
                await connection.exec_driver_sql(
                    f"CREATE DATABASE {database_name} TEMPLATE template0"
                )
            else:
                await connection.exec_driver_sql(f"DROP DATABASE {database_name}")

    asyncio.run(manage_database(create=True))
    try:
        url = test_server_url.set(database=database_name)
        monkeypatch.setenv(
            "NOINXTRACE_DATABASE_URL", url.render_as_string(hide_password=False)
        )
        yield url
    finally:
        asyncio.run(manage_database(create=False))


@pytest.fixture
def alembic_config():
    return Config(Path(__file__).resolve().parents[2] / "alembic.ini")


@pytest.fixture
def migrated_database(fresh_database, alembic_config):
    command.upgrade(alembic_config, "head")
    return fresh_database


@pytest.fixture
def db_connect():
    return connect
