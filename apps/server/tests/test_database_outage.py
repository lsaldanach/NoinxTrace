"""With no database, every route that needs one answers a retryable 503.

The routes are read from the application, so a new one is covered without being
listed here. No PostgreSQL is needed: the connections fail on loopback sockets.
"""

import logging
import re
import socket
import ssl
import threading
from contextlib import asynccontextmanager, contextmanager
from functools import partial
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import asyncpg
import pytest
from fastapi import Request
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient
from sqlalchemy.exc import (
    DataError,
    DBAPIError,
    IntegrityError,
    InterfaceError,
    OperationalError,
    ProgrammingError,
)
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from app.api.http import outcome_unknown
from app.api.v1.deps import get_context
from app.api.v1.read_access import read_transaction
from app.core.ingest_keys import PUBLIC_ID_BYTES, SECRET_BYTES, IngestKeyService
from app.core.sessions import csrf_token
from app.db.errors import DatabaseUnavailable, is_database_unavailable
from app.db.session import DatabasePool
from app.main import create_app
from tests.conftest import ORIGIN

# Liveness reports the process only and never touches the database.
EXEMPT = {("GET", "/healthz"), ("HEAD", "/healthz")}
# Readiness is a probe: it answers its own 503 text, without a retry hint.
PROBES = {("GET", "/readyz"), ("HEAD", "/readyz")}
TOKEN = "A" * 43
HOST_MARKER = "synthetic-db-user"


@contextmanager
def closing_listener():
    """A server that drops every connection, as a restarting database does."""
    server = socket.create_server(("127.0.0.1", 0))

    def serve():
        while True:
            try:
                server.accept()[0].close()
            except OSError:
                return

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield server.getsockname()[1]
    finally:
        # shutdown wakes a blocked accept where close alone does not.
        try:
            server.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        server.close()


@contextmanager
def silent_listener():
    """A server that accepts in the backlog and never answers."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        yield server.getsockname()[1]


@pytest.fixture
def outage_app(auth_settings, peppers, monkeypatch):
    def build(port):
        monkeypatch.setenv(
            "NOINXTRACE_DATABASE_URL",
            f"postgresql+asyncpg://{HOST_MARKER}@127.0.0.1:{port}/synthetic",
        )
        return create_app(
            settings=auth_settings(otlp_enabled=True),
            peppers=peppers,
            evaluation_autostart=False,
        )

    return build


@contextmanager
def caller(app):
    """A caller whose credentials are well formed, so only the database can fail."""
    key = f"nxt_{'a' * (2 * PUBLIC_ID_BYTES)}_{'b' * (2 * SECRET_BYTES)}"
    headers = {
        "Authorization": f"Bearer {key}",
        "Origin": ORIGIN,
        "X-CSRF-Token": csrf_token(TOKEN),
        "Cookie": f"{app.state.context.settings.session_cookie_name}={TOKEN}",
    }
    with TestClient(app, base_url=ORIGIN, headers=headers) as client:
        yield client


def routes(app):
    return sorted(
        (method, route.path)
        for route in iter_route_contexts(app.routes)
        for method in route.methods
    )


def request(client, method, path):
    path = re.sub(r"\{[^}]+\}", lambda _: str(uuid4()), path)
    return client.request(
        method,
        path,
        params={"project_id": str(uuid4())},
        json={"username": "synthetic-user", "password": "synthetic-password"},
    )


def assert_outage(response):
    assert response.status_code == 503, response.text
    assert response.headers["retry-after"] == "5"
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["code"] == "temporarily_unavailable"
    assert set(response.json()) == {"code", "request_id"}
    assert "set-cookie" not in response.headers
    assert "www-authenticate" not in response.headers


def assert_silent_logs(caplog, port):
    assert "Traceback" not in caplog.text
    for text in (HOST_MARKER, "127.0.0.1", str(port), "SELECT", TOKEN, "b" * 32):
        assert text not in caplog.text


def test_every_route_answers_503_without_a_database(outage_app, caplog):
    """No route passes authentication or readiness without a database.

    Outages after authentication need a real database: see tests/db.
    """
    caplog.set_level(logging.INFO, logger="noinxtrace")
    with closing_listener() as port:
        app = outage_app(port)
        registered = set(routes(app))
        assert EXEMPT | PROBES <= registered, "an exemption names no route"
        wrong = []
        with caller(app) as client:
            for method, path in sorted(registered):
                response = request(client, method, path)
                if (method, path) in EXEMPT:
                    assert response.status_code == 200
                elif (method, path) in PROBES:
                    assert response.status_code == 503
                elif (
                    response.status_code != 503
                    or response.headers.get("retry-after") != "5"
                ):
                    wrong.append((method, path, response.status_code))
                else:
                    assert_outage(response)
        assert not wrong
        assert_silent_logs(caplog, port)


@pytest.mark.parametrize(
    ("failure", "logged"),
    [
        ("refused", "ConnectionRefusedError"),
        ("timeout", "TimeoutError"),
        ("certificate", "SSLCertVerificationError"),
    ],
)
def test_a_failed_connection_is_an_outage_logged_by_type_only(
    outage_app, caplog, monkeypatch, failure, logged
):
    async def rejected(*args, **kwargs):
        raise ssl.SSLCertVerificationError(f"certificate of {HOST_MARKER} rejected")

    caplog.set_level(logging.INFO, logger="noinxtrace")
    with silent_listener() as port:
        if failure == "refused":
            with socket.create_server(("127.0.0.1", 0)) as free:
                port = free.getsockname()[1]
        elif failure == "timeout":
            connect = partial(asyncpg.connect, timeout=0.2)
            monkeypatch.setattr(asyncpg, "connect", connect)
        else:
            monkeypatch.setattr(asyncpg, "connect", rejected)
        with caller(outage_app(port)) as client:
            assert_outage(client.get("/v1/session"))
        assert f"database connection failed type={logged}" in caplog.text
        assert_silent_logs(caplog, port)


@pytest.mark.parametrize(
    "logging_name,echo", [(None, False), ("synthetic", False), ("synthetic", True)]
)
def test_pool_diagnostics_keep_event_level_and_type(caplog, logging_name, echo):
    marker = "synthetic-private-pool-detail"

    class Connection:
        def rollback(self):
            raise asyncpg.ConnectionDoesNotExistError(marker)

        def close(self):
            pass

    pool = DatabasePool(Connection, logging_name=logging_name, echo=echo)
    logger_name = "app.db.session.DatabasePool"
    if logging_name:
        logger_name += f".{logging_name}"
    with caplog.at_level(logging.INFO, logger=logger_name):
        pool.connect().invalidate(asyncpg.ConnectionDoesNotExistError(marker))
        pool.connect().close()
        pool.dispose()

    records = [record for record in caplog.records if record.name == logger_name]
    formatter = logging.Formatter("%(levelname)s %(name)s %(message)s")
    rendered = "\n".join(formatter.format(record) for record in records)
    assert any(
        record.levelno == logging.INFO
        and "Invalidate connection" in record.getMessage()
        and "ConnectionDoesNotExistError" in record.getMessage()
        for record in records
    )
    assert any(
        record.levelno == logging.ERROR
        and "Exception during reset or similar type=ConnectionDoesNotExistError"
        in record.getMessage()
        for record in records
    )
    assert all(
        record.exc_info is None and record.exc_text is None for record in records
    )
    assert marker not in rendered
    assert "Traceback" not in rendered


class Driver(Exception):
    def __init__(self, sqlstate):
        self.sqlstate = sqlstate


def driver_error(kind, sqlstate, **options):
    return kind("statement", {}, Driver(sqlstate), **options)


@pytest.mark.parametrize(
    "error",
    [
        DatabaseUnavailable(),
        PoolTimeoutError(),
        driver_error(InterfaceError, None, connection_invalidated=True),
        driver_error(OperationalError, "57014"),
        driver_error(DBAPIError, "25006"),
        driver_error(DBAPIError, "28P01"),
        driver_error(DBAPIError, "40001"),
        driver_error(DBAPIError, "57P01"),
        driver_error(DBAPIError, "57P03"),
        driver_error(DBAPIError, "08006"),
        driver_error(DBAPIError, "53300"),
        driver_error(DBAPIError, None, connection_invalidated=True),
    ],
)
def test_unavailable_errors(error):
    assert is_database_unavailable(error)


@pytest.mark.parametrize(
    "error",
    [
        driver_error(IntegrityError, "23505"),
        driver_error(ProgrammingError, "42P01"),
        driver_error(DataError, "22012"),
        driver_error(OperationalError, "54000"),
        driver_error(OperationalError, "55000"),
        driver_error(DBAPIError, "08P01"),
        driver_error(DBAPIError, "40002"),
        driver_error(InterfaceError, None),
        driver_error(DBAPIError, None),
        OSError(),
        ConnectionRefusedError(),
        TimeoutError(),
        RuntimeError(),
    ],
)
def test_defects_and_unrelated_errors_are_not_outages(error):
    assert not is_database_unavailable(error)


@pytest.mark.parametrize(
    "error",
    [driver_error(IntegrityError, "23505"), OSError("synthetic file error")],
)
def test_other_failures_stay_500(auth_settings, peppers, error):
    app = create_app(
        settings=auth_settings(), peppers=peppers, session_factory=object()
    )

    @app.get("/v1/_probe/fail")
    async def fail():
        raise error

    with TestClient(app, base_url=ORIGIN) as client:
        response = client.get("/v1/_probe/fail")
    assert response.status_code == 500
    assert "retry-after" not in response.headers


def test_read_timeout_after_paid_send_does_not_invite_retry(auth_settings, peppers):
    @asynccontextmanager
    async def session():
        db = MagicMock()
        db.execute = AsyncMock(side_effect=driver_error(DBAPIError, "57014"))
        yield db

    app = create_app(settings=auth_settings(), peppers=peppers, session_factory=session)

    @app.get("/v1/_probe/paid-result")
    async def paid_result(request: Request):
        with outcome_unknown(request):
            async with read_transaction(get_context(request)):
                pytest.fail("the read should have timed out")

    with TestClient(app, base_url=ORIGIN) as client:
        response = client.get("/v1/_probe/paid-result")
    assert response.status_code == 503
    assert response.json() == {
        "code": "temporarily_unavailable",
        "request_id": response.headers["x-request-id"],
    }
    assert "retry-after" not in response.headers


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (driver_error(DBAPIError, "40P01"), 503),
        (driver_error(OperationalError, "55P03"), 503),
        (driver_error(IntegrityError, "23505"), 500),
        (driver_error(ProgrammingError, "42P01"), 500),
        (driver_error(OperationalError, "54000"), 500),
    ],
)
def test_ingest_retries_conflicts_but_not_defects(
    auth_settings, peppers, monkeypatch, error, status
):
    async def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(IngestKeyService, "verify", fail)
    app = create_app(
        settings=auth_settings(), peppers=peppers, session_factory=no_database
    )
    with caller(app) as client:
        response = client.post("/v1/ingest")
    assert response.status_code == status
    assert response.headers.get("retry-after") == ("5" if status == 503 else None)


@asynccontextmanager
async def no_database():
    yield MagicMock()
