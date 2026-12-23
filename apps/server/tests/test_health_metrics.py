"""Probe and scrape contracts, including synthetic disclosure markers."""

import asyncio
import json
import logging
import re
from contextlib import asynccontextmanager
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from alembic import command
from asyncpg import ConnectionDoesNotExistError
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.util.concurrency import greenlet_spawn

from app.api import health
from app.api.v1 import ingest as ingest_api
from app.core.ingest_keys import IngestKeyService
from app.core.metrics import Metrics, MetricsPool
from app.core.settings import MetricsSettings, SettingsError, load_metrics_settings
from app.db.session import create_database_engine
from app.main import create_app
from tests.db import conftest as db_fixtures

alembic_config = db_fixtures.alembic_config
test_server_url = db_fixtures.test_server_url
fresh_database = db_fixtures.fresh_database
migrated_database = db_fixtures.migrated_database

ORIGIN = "https://dashboard.test"
PROJECT = "synthetic-private-project"
PROMPT = "synthetic-private-prompt"
KEY = "synthetic-private-key"
REQUEST_ID = UUID("b45ca179-681d-48f9-a263-158635938ef0")
EXCEPTION = "synthetic-private-driver-exception"
FIXTURE = (
    Path(__file__).resolve().parents[3] / "docs/contracts/v1/fixtures/valid-nested.json"
)


class Database:
    def __init__(self):
        self.revisions = [health._code_head()]
        self.probes = 0
        self.down = False
        self.slow = False

    @asynccontextmanager
    async def session(self):
        yield self

    @asynccontextmanager
    async def begin(self):
        yield

    async def execute(self, query):
        self.probes += 1
        assert str(query) == "SELECT version_num FROM public.alembic_version LIMIT 2"
        if self.slow:
            await asyncio.Event().wait()
        if self.down:
            raise OperationalError(
                EXCEPTION,
                {"internal": EXCEPTION},
                ConnectionDoesNotExistError(EXCEPTION),
                connection_invalidated=True,
            )
        return SimpleNamespace(
            scalars=lambda: SimpleNamespace(all=lambda: self.revisions)
        )


def assert_probe(response, status, word):
    assert response.status_code == status
    assert response.text == word
    assert response.headers["content-type"].startswith("text/plain")
    assert response.headers["cache-control"] == "no-store"
    assert "x-request-id" not in response.headers


def test_liveness_and_readiness_follow_database_and_exact_head(
    probe_app, auth_settings, caplog
):
    db = Database()
    assert db.revisions[0]
    # The runner scans the database at startup; this test counts probes alone.
    settings = auth_settings(evaluation_autostart=False)
    app = probe_app(settings=settings, session_factory=db.session)
    with (
        TestClient(app, base_url=ORIGIN) as client,
        caplog.at_level(logging.WARNING, logger="noinxtrace.health"),
    ):
        assert_probe(client.get("/healthz"), 200, "ok")
        assert db.probes == 0
        assert_probe(client.get("/readyz"), 200, "ready")
        head = db.revisions[0]
        for revisions in (["stale_revision"], [], [head, "extra"]):
            db.revisions = revisions
            assert_probe(client.get("/readyz"), 503, "unavailable")
        db.revisions = [head]
        db.down = True
        assert_probe(client.get("/readyz"), 503, "unavailable")
        assert_probe(client.get("/healthz"), 200, "ok")
        assert db.probes == 5
        db.down = False
        assert_probe(client.get("/readyz"), 200, "ready")
    assert [r.getMessage() for r in caplog.records] == [
        "schema_revision_mismatch",
        "schema_revision_mismatch",
        "schema_revision_mismatch",
        "schema_probe_failed",
    ]
    assert all(record.exc_info is None for record in caplog.records)


def test_readiness_timeout_and_missing_head(probe_app, monkeypatch):
    db = Database()
    db.slow = True
    monkeypatch.setattr(health, "_READINESS_TIMEOUT_SECONDS", 0.03)
    app = probe_app(session_factory=db.session)
    with TestClient(app, base_url=ORIGIN) as client:
        assert_probe(client.get("/readyz"), 503, "unavailable")
        assert db.probes == 1
    monkeypatch.setattr(health, "_code_head", lambda: None)
    app = probe_app(session_factory=db.session)
    with TestClient(app, base_url=ORIGIN) as client:
        assert_probe(client.get("/readyz"), 503, "unavailable")
        assert db.probes == 1


def test_concurrent_readiness_shares_one_checkout_despite_cancellation():
    async def exercise():
        started = asyncio.Event()
        release = asyncio.Event()
        head = "revision"
        attempts = 0

        class DelayedDatabase(Database):
            async def execute(self, query):
                nonlocal attempts
                attempts += 1
                started.set()
                await release.wait()
                return SimpleNamespace(
                    scalars=lambda: SimpleNamespace(all=lambda: [head])
                )

        check = health._ReadinessCheck(DelayedDatabase().session, head)
        first = asyncio.create_task(check.ready())
        await asyncio.wait_for(started.wait(), timeout=1)
        second = asyncio.create_task(check.ready())
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        release.set()
        assert await asyncio.wait_for(second, timeout=1) is True
        assert attempts == 1
        assert await check.ready() is True
        assert attempts == 2

    asyncio.run(exercise())


def test_probe_rejections_remain_minimal(probe_app, stub_session_factory):
    app = probe_app(session_factory=stub_session_factory)
    with TestClient(app, base_url=ORIGIN) as client:
        assert_probe(
            client.get("/healthz", headers={"Host": PROJECT}), 403, "unavailable"
        )
        assert_probe(client.post("/readyz", content=PROMPT), 405, "unavailable")
        redirected = client.get(f"/healthz/?marker={PROMPT}", follow_redirects=False)
        assert_probe(redirected, 404, "unavailable")
        assert "location" not in redirected.headers


def test_metrics_off_by_default(probe_app, stub_session_factory, monkeypatch):
    monkeypatch.delenv("NOINXTRACE_METRICS_PORT", raising=False)
    monkeypatch.setenv("NOINXTRACE_METRICS_HOST", "192.0.2.5")

    def unexpected_listener(*args):
        pytest.fail("Disabled metrics opened a listener")

    monkeypatch.setattr(health, "MetricsListener", unexpected_listener)
    app = probe_app(session_factory=stub_session_factory)
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.get("/metrics").status_code == 404


@pytest.mark.parametrize(
    "config",
    [
        {"NOINXTRACE_METRICS_PORT": "65536"},
        {"NOINXTRACE_METRICS_PORT": "0"},
        {"NOINXTRACE_METRICS_PORT": ""},
        {"NOINXTRACE_METRICS_PORT": "9101", "NOINXTRACE_METRICS_HOST": "0.0.0.0"},
        {"NOINXTRACE_METRICS_PORT": "9101", "NOINXTRACE_METRICS_HOST": "::"},
        {
            "NOINXTRACE_METRICS_PORT": "9101",
            "NOINXTRACE_METRICS_HOST": "::ffff:0.0.0.0",
        },
        {"NOINXTRACE_METRICS_PORT": "9101", "NOINXTRACE_METRICS_HOST": "203.0.113.8"},
        {"NOINXTRACE_METRICS_PORT": "9101", "NOINXTRACE_METRICS_HOST": PROJECT},
    ],
)
def test_invalid_metrics_settings_fail_closed(config):
    with pytest.raises(SettingsError) as error:
        load_metrics_settings(config)
    assert PROJECT not in str(error.value)


def test_metrics_settings_require_explicit_address_override():
    assert load_metrics_settings(
        {"NOINXTRACE_METRICS_PORT": "9101"}
    ) == MetricsSettings(port=9101)
    assert load_metrics_settings(
        {"NOINXTRACE_METRICS_PORT": "9101", "NOINXTRACE_METRICS_HOST": "192.168.0.5"}
    ) == MetricsSettings(port=9101, host="192.168.0.5")


def scrape(app, *, path="/metrics", headers=None):
    host, port = app.state.metrics_listener.server_address
    connection = HTTPConnection(host, port, timeout=3)
    try:
        connection.request("GET", path, headers=headers or {})
        response = connection.getresponse()
        return response.status, response.headers, response.read().decode("ascii")
    finally:
        connection.close()


def test_scrape_contains_only_fixed_series_even_during_outage(probe_app, monkeypatch):
    db = Database()
    committed_batches = set()
    monkeypatch.setattr(
        health, "load_metrics_settings", lambda: MetricsSettings(port=0)
    )
    monkeypatch.setattr("app.api.http.uuid4", lambda: REQUEST_ID)

    async def verify(service, session, presented, *, request_id):
        assert session is db
        assert presented == KEY
        assert request_id == str(REQUEST_ID)
        return SimpleNamespace(
            project_id=UUID(int=1), public_id="synthetic-public-key-id", name=PROJECT
        )

    async def commit(sessions, project_id, batch, metrics=None, keyring=None):
        assert project_id == UUID(int=1)
        assert batch.spans[0]["name"] == PROMPT
        if db.down:
            raise OSError(EXCEPTION)
        count = len(batch.spans)
        duplicate = batch.batch_id in committed_batches
        committed_batches.add(batch.batch_id)
        return {
            "batch_id": batch.batch_id,
            "accepted": 0 if duplicate else count,
            "duplicates": count if duplicate else 0,
        }

    monkeypatch.setattr(IngestKeyService, "verify", verify)
    monkeypatch.setattr(ingest_api, "commit_batch", commit)
    app = probe_app(session_factory=db.session)
    payload = json.loads(FIXTURE.read_bytes())
    payload["spans"][0]["name"] = PROMPT
    payload["spans"][0]["input"] = {"state": "captured", "value": {"text": PROJECT}}
    headers = {"Authorization": f"Bearer {KEY}", "X-Request-ID": str(REQUEST_ID)}
    marker_path = f"/metrics?marker={PROMPT}"
    with TestClient(app, base_url=ORIGIN) as client:
        assert app.state.metrics_listener.server_address[0] == "127.0.0.1"
        assert scrape(app, headers={"Host": "dashboard.test"})[::2] == (404, "")
        assert scrape(app, headers={"Origin": ORIGIN})[::2] == (404, "")
        assert scrape(app, path=marker_path)[::2] == (404, "")
        assert client.get("/metrics").status_code == 404
        assert scrape(app, path="/healthz")[::2] == (404, "")
        initial_status, _, initial = scrape(app)
        assert initial_status == 200

        response = client.post("/v1/ingest", json=payload, headers=headers)
        assert response.json()["accepted"] == len(payload["spans"])
        assert response.headers["x-request-id"] == str(REQUEST_ID)
        retry = client.post("/v1/ingest", json=payload, headers=headers)
        assert retry.json()["duplicates"] == len(payload["spans"])
        response = client.post("/v1/ingest", json=payload)
        assert response.json()["code"] == "unauthenticated"
        started_at = payload["spans"][0]["started_at"]
        payload["spans"][0]["started_at"] = "2026-02-31T12:00:00.000000Z"
        response = client.post("/v1/ingest", json=payload, headers=headers)
        assert response.json()["code"] == "invalid_batch"
        assert response.json()["pointer"].startswith("/spans/0/")
        payload["spans"][0]["started_at"] = started_at
        db.down = True
        response = client.post("/v1/ingest", json=payload, headers=headers)
        assert response.json()["code"] == "temporarily_unavailable"
        outputs = []
        for path, status, word in (
            ("/healthz", 200, "ok"),
            ("/readyz", 503, "unavailable"),
        ):
            probe = client.get(path, headers=headers, params={"marker": PROMPT})
            assert_probe(probe, status, word)
            outputs.extend((probe.text, str(probe.headers)))
        app.state.metrics.rejected(EXCEPTION)
        status, scrape_headers, final = scrape(app)
        assert status == 200
        assert (
            scrape_headers["content-type"] == "text/plain; version=0.0.4; charset=utf-8"
        )
        assert scrape_headers["cache-control"] == "no-store"
        assert "server" not in scrape_headers
        assert "access-control-allow-origin" not in scrape_headers
        assert "x-request-id" not in scrape_headers
        outputs.extend((initial, final, str(scrape_headers)))
        for marker in (PROJECT, PROMPT, KEY, str(REQUEST_ID), EXCEPTION):
            assert all(marker not in output for output in outputs)

    def samples(body):
        return dict(
            line.rsplit(" ", 1)
            for line in body.splitlines()
            if not line.startswith("#")
        )

    before, after = samples(initial), samples(final)
    assert before.keys() == after.keys()
    assert len(after) == 15
    assert set(re.findall(r"[{,](\w+)=", final)) == {"result", "code"}
    for series, count in {
        'noinxtrace_ingest_spans_total{result="accepted"}': len(payload["spans"]),
        'noinxtrace_ingest_spans_total{result="duplicate"}': len(payload["spans"]),
        'noinxtrace_ingest_rejected_requests_total{code="unauthenticated"}': 1,
        'noinxtrace_ingest_rejected_requests_total{code="invalid_batch"}': 1,
        'noinxtrace_ingest_rejected_requests_total{code="temporarily_unavailable"}': 1,
        "noinxtrace_request_duration_seconds_count": 5,
    }.items():
        assert int(after[series]) - int(before[series]) == count
    assert float(after["noinxtrace_request_duration_seconds_sum"]) > 0
    with pytest.raises(OSError):
        scrape(app)


def test_pool_checkout_wait_timeout_and_in_use_scrape():
    class Connection:
        def rollback(self):
            pass

        def close(self):
            pass

    async def exercise():
        pool = MetricsPool(Connection, pool_size=1, max_overflow=0, timeout=0.01)
        metrics = Metrics(SimpleNamespace(pool=pool))
        try:
            connection = await greenlet_spawn(pool.connect)
            try:
                assert (
                    b"noinxtrace_db_pool_in_use_connections 1\n" in metrics.exposition()
                )
                with pytest.raises(PoolTimeoutError):
                    await greenlet_spawn(pool.connect)
                assert (
                    b"noinxtrace_db_pool_in_use_connections 1\n" in metrics.exposition()
                )
            finally:
                await greenlet_spawn(connection.close)
            scrape_result = metrics.exposition()
            assert b"noinxtrace_db_pool_in_use_connections 0\n" in scrape_result
            assert b"noinxtrace_db_pool_wait_seconds_count 2\n" in scrape_result
            assert (
                float(re.search(rb"db_pool_wait_seconds_sum (.+)", scrape_result)[1])
                >= 0.01
            )
        finally:
            await greenlet_spawn(pool.dispose)

    asyncio.run(exercise())


def test_pg_readiness_follows_alembic_downgrade_and_upgrade(
    migrated_database, alembic_config, auth_settings, peppers
):
    engine = create_database_engine()
    # The runner's scans would add to the pool checkouts counted below.
    settings = auth_settings(evaluation_autostart=False)
    app = create_app(settings=settings, peppers=peppers, engine=engine)
    with TestClient(app, base_url=ORIGIN) as client:
        assert_probe(client.get("/readyz"), 200, "ready")
        command.downgrade(alembic_config, "-1")
        assert_probe(client.get("/readyz"), 503, "unavailable")
        assert_probe(client.get("/healthz"), 200, "ok")
        command.upgrade(alembic_config, "head")
        assert_probe(client.get("/readyz"), 200, "ready")
        assert (
            b"noinxtrace_db_pool_wait_seconds_count 3\n"
            in app.state.metrics.exposition()
        )
