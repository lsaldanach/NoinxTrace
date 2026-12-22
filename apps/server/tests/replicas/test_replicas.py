"""Two real API processes, one runner process and one PostgreSQL, on loopback.

Every credential and value here is synthetic. The replicas run the production
application under a small h11 transport with a provider double. Nothing here
starts Docker, so this says nothing about the Compose files.
"""

import asyncio
import json
import os
import runpy
import subprocess
import sys
import time
from collections import Counter
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import sqlalchemy as sa
from httpx2 import AsyncClient
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.ingest_keys import IngestKeyService, Peppers
from app.core.sessions import csrf_token, session_digest
from app.db.admission import take_slot
from app.db.models import (
    BrowserSession,
    EvalRun,
    Job,
    Membership,
    Price,
    Principal,
    Project,
    ProjectJobBudget,
    Span,
)
from app.db.session import create_session_factory
from app.ingest.storage import commit_batch
from app.ingest.validation import Batch
from app.read.cursors import utc_text
from tests.db import conftest as db_fixtures

test_server_url = db_fixtures.test_server_url
fresh_database = db_fixtures.fresh_database
alembic_config = db_fixtures.alembic_config
migrated_database = db_fixtures.migrated_database

SERVER = Path(__file__).resolve().parents[2]
ORIGIN = "https://dashboard.test"
PEPPER = "k7Qz3vLm9XtR2bWn5HcY8dFg1JsP4aEu6oVi0TyZ"
TOKEN = "A" * 43
COOKIE = f"__Host-noinxtrace_session={TOKEN}"
HEADERS = {"Origin": ORIGIN, "X-CSRF-Token": csrf_token(TOKEN)}
# Quotas far above what a race sends, so only the case under test is limited.
OPEN_QUOTA = {
    "NOINXTRACE_INGEST_BURST": "1000",
    "NOINXTRACE_INGEST_KEY_BURST": "1000",
}


class Process:
    def __init__(self, module, env, log):
        self.log = log
        with log.open("w") as errors:
            self.process = subprocess.Popen(
                [sys.executable, "-B", "-m", module],
                cwd=SERVER,
                env=env,
                stdout=subprocess.PIPE,
                stderr=errors,
                text=True,
            )

    def port(self):
        line = self.process.stdout.readline()
        assert line.strip().isdigit(), self.log.read_text()
        return int(line)

    def kill(self):
        # Only ever the process this object started.
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(timeout=20)
        self.process.stdout.close()


class Stack:
    def __init__(self, env, tmp_path, sessions):
        self.env, self.tmp_path, self.db = env, tmp_path, sessions
        self.processes = []

    def start(self, module="tests.replicas.http_server"):
        log = self.tmp_path / f"process-{len(self.processes)}.log"
        process = Process(module, self.env, log)
        self.processes.append(process)
        return process

    def replica(self):
        process = self.start()
        port = process.port()
        client = AsyncClient(
            base_url=f"http://127.0.0.1:{port}",
            headers={"Cookie": COOKIE},
            timeout=60,
        )
        return SimpleNamespace(process=process, port=port, client=client)

    def sends(self):
        path = Path(self.env["REPLICA_SENDS_FILE"])
        return len(path.read_text().splitlines()) if path.exists() else 0

    async def connections(self):
        """Open server connections of the stack, by process kind."""
        async with self.db() as db:
            rows = await db.execute(
                sa.text(
                    "SELECT application_name, count(*) FROM pg_stat_activity"
                    " WHERE datname = current_database()"
                    " AND application_name LIKE 'noinxtrace-%'"
                    " GROUP BY application_name"
                )
            )
            return dict(rows.all())


@asynccontextmanager
async def stack(url, tmp_path, **settings):
    owner = create_async_engine(url, hide_parameters=True)
    sessions = create_session_factory(owner)
    role, password = f"replica_runtime_{uuid4().hex}", uuid4().hex
    grants = runpy.run_path(str(SERVER / "container-migrate.py"))["GRANTS"]
    async with owner.begin() as conn:
        await conn.exec_driver_sql(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'")
        for grant in grants:
            await conn.exec_driver_sql(grant.replace("noinxtrace_runtime", role))
    env = {k: v for k, v in os.environ.items() if not k.startswith("NOINXTRACE_")}
    env |= {
        "NOINXTRACE_DATABASE_URL": url.set(
            username=role, password=password
        ).render_as_string(hide_password=False),
        "NOINXTRACE_INGEST_KEY_PEPPER": PEPPER,
        "NOINXTRACE_ALLOWED_ORIGINS": ORIGIN,
        "NOINXTRACE_ALLOWED_HOSTS": "127.0.0.1",
        "NOINXTRACE_EVALUATION_AUTOSTART": "false",
        "REPLICA_SENDS_FILE": str(tmp_path / "sends"),
        "REPLICA_PROVIDER_SECONDS": "3",
        **settings,
    }
    running = Stack(env, tmp_path, sessions)
    replicas = []
    try:
        await seed(running)
        replicas = [running.replica(), running.replica()]
        running.a, running.b = replicas
        yield running
    finally:
        for replica in replicas:
            await replica.client.aclose()
        for process in running.processes:
            process.kill()
        async with owner.begin() as conn:
            await conn.exec_driver_sql(f"DROP OWNED BY {role}")
        # A killed process's backends exit on their own; the database is
        # dropped right after this.
        for _ in range(100):
            async with owner.connect() as conn:
                left = await conn.scalar(
                    sa.text(
                        "SELECT count(*) FROM pg_stat_activity WHERE usename = :role"
                    ),
                    {"role": role},
                )
            if not left:
                break
            await asyncio.sleep(0.1)
        async with owner.begin() as conn:
            await conn.exec_driver_sql(f"DROP ROLE {role}")
        await owner.dispose()


async def seed(running):
    now = datetime.now(UTC)
    running.actor = uuid4()
    running.home, running.other = uuid4(), uuid4()
    service = IngestKeyService(Peppers(1, {1: PEPPER}))
    async with running.db.begin() as db:
        db.add_all(
            Project(
                id=project,
                name="Synthetic",
                search_text_enabled=True,
                replay_enabled=True,
            )
            for project in (running.home, running.other)
        )
        db.add(
            Principal(
                id=running.actor,
                username="fixture-admin",
                password_hash="$argon2id$fixture",
                created_at=now,
            )
        )
        await db.flush()
        db.add_all(
            Membership(
                principal_id=running.actor,
                project_id=project,
                role="admin",
                created_at=now,
            )
            for project in (running.home, running.other)
        )
        db.add(
            BrowserSession(
                token_digest=session_digest(TOKEN),
                principal_id=running.actor,
                created_at=now,
                last_seen_at=now,
                expires_at=now + timedelta(days=1),
            )
        )
        db.add_all(
            ProjectJobBudget(project_id=project, currency="USD", limit_units=100)
            for project in (running.home, running.other)
        )
        db.add(
            Price(
                id=uuid4(),
                provider="openai",
                model="fixture-model",
                version="fixture-v1",
                currency="USD",
                input_per_million=20,
                output_per_million=25,
                effective_from=now - timedelta(days=1),
            )
        )
        running.keys = []
        for project in (running.home, running.home, running.other):
            running.keys.append(await service.create(db, project))


def span(trace_id=None, span_id=None, name="Synthetic operation", **extra):
    return {
        "trace_id": trace_id or str(uuid4()),
        "span_id": span_id or str(uuid4()),
        "parent_span_id": None,
        "started_at": utc_text(datetime.now(UTC)),
        "name": name,
        "kind": "model",
        "status": "success",
        "duration_ns": 1,
        "capture_policy_version": 1,
        **extra,
    }


def batch(*spans):
    return {"schema_version": 1, "batch_id": str(uuid4()), "spans": list(spans)}


def ingest(replica, issued, payload):
    return replica.client.post(
        "/v1/ingest",
        headers={"Authorization": f"Bearer {issued.key}"},
        json=payload,
    )


async def stored_spans(running):
    async with running.db() as db:
        return set(map(str, await db.scalars(sa.select(Span.span_id))))


def test_project_and_key_quotas_hold_across_replicas(migrated_database, tmp_path):
    async def exercise():
        async with stack(
            migrated_database,
            tmp_path,
            # A project share of 32, above each burst: only the quotas refuse.
            NOINXTRACE_INGEST_MAX_IN_FLIGHT="128",
            NOINXTRACE_INGEST_BURST="5",
            NOINXTRACE_INGEST_REQUESTS_PER_MINUTE="1",
            NOINXTRACE_INGEST_KEY_BURST="3",
            NOINXTRACE_INGEST_KEY_REQUESTS_PER_MINUTE="1",
        ) as running:
            replicas = (running.a, running.b)
            first, second, other = running.keys

            async def burst(issued):
                responses = await asyncio.gather(
                    *(ingest(replicas[n % 2], issued, batch(span())) for n in range(20))
                )
                return Counter(response.status_code for response in responses)

            assert await burst(first) == {200: 3, 429: 17}  # the key share
            assert await burst(second) == {200: 2, 429: 18}  # the project share
            assert await burst(other) == {200: 3, 429: 17}  # its own project
            # A new process starts from the stored buckets, not from a full one.
            running.a.process.kill()
            fresh = running.replica()
            async with fresh.client:
                refused = await ingest(fresh, first, batch(span()))
            assert refused.status_code == 429
            assert 1 <= int(refused.headers["retry-after"]) <= 60
            assert len(await stored_spans(running)) == 8

    asyncio.run(exercise())


def test_batch_races_count_each_span_once(migrated_database, tmp_path):
    async def exercise():
        async with stack(migrated_database, tmp_path, **OPEN_QUOTA) as running:
            replicas = (running.a, running.b)
            issued = running.keys[0]
            expected, observed = set(), Counter()
            for _ in range(10):
                same = batch(span(), span(), span())
                expected |= {item["span_id"] for item in same["spans"]}
                responses, seen = await asyncio.gather(
                    asyncio.gather(*(ingest(r, issued, same) for r in replicas * 3)),
                    running.connections(),
                )
                observed |= Counter(seen)
                assert [r.status_code for r in responses] == [200] * 6
                assert sum(r.json()["accepted"] for r in responses) == 3
                assert sum(r.json()["duplicates"] for r in responses) == 15

                shared = span()
                variants = [
                    batch(span(), {**shared, "name": f"variant {n}"}) for n in range(2)
                ]
                responses = await asyncio.gather(
                    *(
                        ingest(replica, issued, variant)
                        for replica, variant in zip(replicas, variants, strict=True)
                    )
                )
                assert sorted(r.status_code for r in responses) == [200, 409]
                for response, variant in zip(responses, variants, strict=True):
                    if response.status_code == 200:
                        assert response.json()["accepted"] == 2
                        expected |= {item["span_id"] for item in variant["spans"]}
                    else:
                        assert response.json()["code"] == "span_conflict"
                # The losing batch left none of its spans behind.
                assert await stored_spans(running) == expected
            print(f"peak connections during batch races: {dict(observed)}")

    asyncio.run(exercise())


def test_revocation_applies_to_every_replica_at_once(migrated_database, tmp_path):
    async def exercise():
        async with stack(migrated_database, tmp_path, **OPEN_QUOTA) as running:
            a, b = running.a, running.b
            issued = running.keys[0]
            for replica in (a, b):
                assert (await ingest(replica, issued, batch(span()))).status_code == 200
                assert (await replica.client.get("/v1/session")).status_code == 200
            revoked = await a.client.post(
                f"/v1/projects/{running.home}/ingest-keys/"
                f"{issued.info.public_id}/revoke",
                headers=HEADERS,
            )
            assert revoked.status_code == 200, revoked.text
            for replica in (b, a):
                assert (await ingest(replica, issued, batch(span()))).status_code == 401
            logout = await b.client.delete("/v1/session", headers=HEADERS)
            assert logout.status_code == 204
            # The other replica's client still presents the old cookie.
            assert (await a.client.get("/v1/session")).status_code == 401

    asyncio.run(exercise())


def test_login_throttle_counts_failures_from_every_replica(migrated_database, tmp_path):
    async def exercise():
        async with stack(
            migrated_database, tmp_path, NOINXTRACE_LOGIN_MAX_FAILURES="3"
        ) as running:
            replicas = (running.a, running.b)
            statuses = []
            for n in range(6):
                response = await replicas[n % 2].client.post(
                    "/v1/session",
                    headers={"Origin": ORIGIN},
                    json={"username": "nobody-here", "password": "synthetic-wrong-1"},
                )
                statuses.append(response.status_code)
            assert statuses.count(401) == 3 and statuses[-2:] == [429, 429], statuses

    asyncio.run(exercise())


async def upload(replica, path, headers):
    """Send the head and one byte of a body, so the request stays in flight."""
    reader, writer = await asyncio.open_connection("127.0.0.1", replica.port)
    head = {"Host": "127.0.0.1", "Content-Length": "64", **headers}
    lines = "".join(f"{name}: {value}\r\n" for name, value in head.items())
    writer.write(f"POST {path} HTTP/1.1\r\n{lines}\r\n{{".encode("ascii"))
    await writer.drain()
    return reader, writer


def bearer(issued):
    return {
        "Authorization": f"Bearer {issued.key}",
        "Content-Type": "application/json",
    }


async def advisory_locks(running):
    async with running.db() as db:
        return await db.scalar(
            sa.text(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'"
                " AND database = (SELECT oid FROM pg_database"
                " WHERE datname = current_database())"
            )
        )


async def locks_reach(running, count):
    for _ in range(200):
        if await advisory_locks(running) == count:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"expected {count} held slots")


def test_in_flight_slots_are_shared_and_freed_when_a_replica_dies(
    migrated_database, tmp_path
):
    async def exercise():
        async with stack(
            migrated_database,
            tmp_path,
            NOINXTRACE_INGEST_MAX_IN_FLIGHT="2",
            NOINXTRACE_INGEST_BODY_TIMEOUT_SECONDS="60",
            **OPEN_QUOTA,
        ) as running:
            issued = running.keys[0]
            # A share of one per project, so two projects fill both global slots.
            held = [
                await upload(running.a, "/v1/ingest", bearer(key))
                for key in (running.keys[0], running.keys[2])
            ]
            try:
                await locks_reach(running, 4)
                busy = await ingest(running.b, issued, batch(span()))
                assert busy.status_code == 503
                assert busy.json()["code"] == "temporarily_unavailable"
                assert busy.headers["retry-after"] == "5"
                print(f"connections with 2 slots held: {await running.connections()}")
                running.a.process.kill()
                await locks_reach(running, 0)
                assert (
                    await ingest(running.b, issued, batch(span()))
                ).status_code == 200
            finally:
                for _, writer in held:
                    writer.close()

    asyncio.run(exercise())


def test_one_project_cannot_take_every_ingest_slot(migrated_database, tmp_path):
    async def exercise():
        async with stack(
            migrated_database,
            tmp_path,
            NOINXTRACE_INGEST_MAX_IN_FLIGHT="8",  # a share of two per project
            NOINXTRACE_INGEST_BODY_TIMEOUT_SECONDS="60",
            **OPEN_QUOTA,
        ) as running:
            replicas = (running.a, running.b)
            busy, quiet = running.keys[0], running.keys[2]
            held = [await upload(r, "/v1/ingest", bearer(busy)) for r in replicas]
            try:
                await locks_reach(running, 4)
                for replica in replicas:
                    refused = await ingest(replica, busy, batch(span()))
                    assert refused.status_code == 503, refused.text
                    # The key is another one of the same project.
                    sibling = await ingest(replica, running.keys[1], batch(span()))
                    assert sibling.status_code == 503, sibling.text
                    accepted = await ingest(replica, quiet, batch(span()))
                    assert accepted.status_code == 200, accepted.text
            finally:
                for _, writer in held:
                    writer.close()

    asyncio.run(exercise())


def test_a_quota_flood_does_not_refuse_another_project(migrated_database, tmp_path):
    async def exercise():
        async with stack(
            migrated_database,
            tmp_path,
            NOINXTRACE_INGEST_BURST="20",
            NOINXTRACE_INGEST_REQUESTS_PER_MINUTE="1",
            NOINXTRACE_INGEST_KEY_BURST="20",
            NOINXTRACE_INGEST_KEY_REQUESTS_PER_MINUTE="1",
        ) as running:
            replicas = (running.a, running.b)
            busy, quiet = running.keys[0], running.keys[2]
            flooding = True
            flood = Counter()

            async def flooder(n):
                while flooding:
                    response = await ingest(replicas[n % 2], busy, batch(span()))
                    flood[response.status_code] += 1

            tasks = [asyncio.create_task(flooder(n)) for n in range(40)]
            try:
                for _ in range(200):
                    if flood[429] >= 20:
                        break
                    await asyncio.sleep(0.05)
                assert flood[429] >= 20, flood
                during = flood[429]
                statuses = []
                for n in range(16):
                    response = await ingest(replicas[n % 2], quiet, batch(span()))
                    statuses.append(response.status_code)
                assert statuses == [200] * 16, (statuses, flood)
                assert flood[429] > during, flood
            finally:
                flooding = False
                await asyncio.gather(*tasks)
            # Refusals are the quota's 429 or the share's 503, never a failure.
            assert set(flood) <= {200, 429, 503}, flood
            print(f"flood statuses: {dict(flood)}")

    asyncio.run(exercise())


def test_slow_submissions_have_a_total_cap(migrated_database, tmp_path):
    async def exercise():
        async with stack(
            migrated_database,
            tmp_path,
            NOINXTRACE_INGEST_MAX_IN_FLIGHT="1",  # the smallest slot pool
            NOINXTRACE_INGEST_BODY_TIMEOUT_SECONDS="30",
            **OPEN_QUOTA,
        ) as running:
            third = uuid4()
            async with running.db.begin() as db:
                db.add(Project(id=third, name="Synthetic third"))
                await db.flush()
                db.add(
                    Membership(
                        principal_id=running.actor,
                        project_id=third,
                        role="admin",
                        created_at=datetime.now(UTC),
                    )
                )
            headers = HEADERS | {
                "Content-Type": "application/json",
                "Idempotency-Key": "synthetic-slow",
                "Cookie": COOKIE,
            }
            for path in ("/v1/eval-runs", "/v1/replay/preview"):
                held = [
                    await upload(running.a, f"{path}?project_id={project}", headers)
                    for project in (running.home, running.other)
                    for _ in range(2)
                ]
                try:
                    # Two locks each: the operator's share and the total.
                    await locks_reach(running, 8)
                    # A project with a free share of its own is still refused.
                    reader, writer = await upload(
                        running.a, f"{path}?project_id={third}", headers
                    )
                    status = await asyncio.wait_for(reader.readline(), timeout=3)
                    assert status.split()[1] == b"429", (path, status)
                    writer.close()
                    # Ingest keeps its connections on the same replica.
                    accepted = await ingest(running.a, running.keys[0], batch(span()))
                    assert accepted.status_code == 200, accepted.text
                finally:
                    for _, writer in held:
                        writer.close()
                await locks_reach(running, 0)

    asyncio.run(exercise())


def test_project_shares_are_deployment_wide(migrated_database, tmp_path):
    async def exercise():
        async with stack(
            migrated_database,
            tmp_path,
            NOINXTRACE_INGEST_BODY_TIMEOUT_SECONDS="5",
        ) as running:
            # Evaluation submissions: two per operator, taken before the body.
            path = f"/v1/eval-runs?project_id={running.home}"
            headers = HEADERS | {
                "Content-Type": "application/json",
                "Idempotency-Key": "synthetic-slow",
                "Cookie": COOKIE,
            }
            held = [await upload(running.a, path, headers) for _ in range(2)]
            try:
                await locks_reach(running, 4)
                reader, writer = await upload(running.b, path, headers)
                status = await asyncio.wait_for(reader.readline(), timeout=3)
                assert status.split()[1] == b"429", status
                writer.close()
                # A stalled upload is cut off, which frees its slot.
                for stalled, _ in held:
                    line = await asyncio.wait_for(stalled.readline(), timeout=15)
                    assert line.split()[1] == b"503", line
                await locks_reach(running, 0)
            finally:
                for _, writer in held:
                    writer.close()

            # Search and preview: hold the shares from another transaction.
            shares = {
                "search": f"search:{running.home}",
                "preview": f"replay-preview:{running.home}:{running.actor}",
            }
            edits = await source(running)
            params = {"project_id": str(running.home)}
            calls = {
                "search": lambda r: r.client.post(
                    "/v1/traces/search",
                    params=params,
                    headers=HEADERS,
                    json={"terms": ["synthetic"]},
                ),
                "preview": lambda r: r.client.post(
                    "/v1/replay/preview", params=params, headers=HEADERS, json=edits
                ),
            }
            for name, scope in shares.items():
                async with running.db() as first, running.db() as second:
                    await take_slot(first, scope, 2)
                    await take_slot(second, scope, 2)
                    for replica in (running.a, running.b):
                        busy = await calls[name](replica)
                        assert busy.status_code == 429, (name, busy.text)
                for replica in (running.a, running.b):
                    free = await calls[name](replica)
                    assert free.status_code == 200, (name, free.text)

    asyncio.run(exercise())


async def source(running):
    item = span(input={"state": "captured", "value": {"message": "synthetic"}})
    await commit_batch(running.db, running.home, Batch(str(uuid4()), [item]))
    return {
        "trace_id": item["trace_id"],
        "span_id": item["span_id"],
        "provider": "openai",
        "model": "fixture-model",
        "prompt": "edited synthetic prompt",
    }


def test_replay_dispatches_once_and_its_share_spans_replicas(
    migrated_database, tmp_path
):
    async def exercise():
        async with stack(migrated_database, tmp_path) as running:
            replicas = (running.a, running.b)
            params = {"project_id": str(running.home)}
            edits = await source(running)

            async def grant(prompt):
                variant = edits | {"prompt": prompt}
                response = await running.a.client.post(
                    "/v1/replay/preview", params=params, headers=HEADERS, json=variant
                )
                assert response.status_code == 200, response.text
                return variant, response.json()

            def confirm(replica, variant, granted):
                return replica.client.post(
                    "/v1/replay",
                    params=params,
                    headers=HEADERS | {"Idempotency-Key": granted["idempotency_key"]},
                    json=variant | {"preview_token": granted["preview_token"]},
                )

            same = await grant("identical")
            responses = await asyncio.gather(*(confirm(r, *same) for r in replicas * 3))
            assert [r.status_code for r in responses] == [202] * 6
            assert len({r.json()["replay_id"] for r in responses}) == 1
            assert running.sends() == 1

            # One operator holds two dispatches across the whole deployment.
            grants = [await grant(f"distinct {n}") for n in range(3)]
            responses = await asyncio.gather(
                *(confirm(replicas[n % 2], *pair) for n, pair in enumerate(grants))
            )
            assert sorted(r.status_code for r in responses) == [202, 202, 429]
            assert running.sends() == 3

            # A replica that dies mid-send leaves a marker, held until its
            # lease expires and never sent again.
            grants = [await grant(f"abandoned {n}") for n in range(3)]
            lost = [
                asyncio.create_task(confirm(running.a, *pair)) for pair in grants[:2]
            ]
            for _ in range(200):
                if running.sends() == 5:
                    break
                await asyncio.sleep(0.05)
            assert running.sends() == 5
            running.a.process.kill()
            await asyncio.gather(*lost, return_exceptions=True)
            assert (await confirm(running.b, *grants[2])).status_code == 429
            retried = await confirm(running.b, *grants[0])
            assert retried.status_code == 202
            assert retried.json()["state"] == "dispatching"
            async with running.db.begin() as db:
                await db.execute(
                    sa.update(Job)
                    .where(Job.state == "dispatching")
                    .values(lease_until=sa.func.clock_timestamp())
                )
            assert (await confirm(running.b, *grants[2])).status_code == 202
            assert running.sends() == 6

    asyncio.run(exercise())


def test_quota_storage_failure_refuses_ingest(migrated_database, tmp_path):
    async def exercise():
        async with stack(migrated_database, tmp_path, **OPEN_QUOTA) as running:
            issued = running.keys[0]
            async with running.db.begin() as db:
                await db.execute(
                    sa.text("LOCK TABLE ingest_quota_buckets IN ACCESS EXCLUSIVE MODE")
                )
                for replica in (running.a, running.b):
                    refused = await ingest(replica, issued, batch(span()))
                    assert refused.status_code == 503, refused.text
                    assert refused.json()["code"] == "temporarily_unavailable"
            assert await stored_spans(running) == set()
            assert (await ingest(running.a, issued, batch(span()))).status_code == 200

    asyncio.run(exercise())


def test_a_separate_runner_finishes_what_a_replica_queued(migrated_database, tmp_path):
    async def exercise():
        async with stack(migrated_database, tmp_path) as running:
            a, b = running.a, running.b
            params = {"project_id": str(running.home)}
            created = await a.client.post(
                "/v1/datasets",
                params=params,
                headers=HEADERS,
                json={"name": "Synthetic cases"},
            )
            assert created.status_code == 201, created.text
            dataset = created.json()["dataset_id"]
            revision = await a.client.post(
                f"/v1/datasets/{dataset}/revisions",
                params=params,
                headers=HEADERS,
                json={
                    "version": 1,
                    "cases": [
                        {
                            "provenance": "synthetic",
                            "input": {"question": "fixture"},
                            "expected_output": "answer",
                        }
                    ],
                },
            )
            assert revision.status_code == 201, revision.text
            payload = {
                "dataset_id": dataset,
                "revision_id": revision.json()["revision_id"],
                "candidate": {
                    "label": "candidate",
                    "outputs": [{"position": 1, "output": "answer"}],
                },
                "evaluators": [{"version": 1, "kind": "exact_match"}],
            }
            submitted = await asyncio.gather(
                *(
                    replica.client.post(
                        "/v1/eval-runs",
                        params=params,
                        headers=HEADERS
                        | {
                            "Content-Type": "application/json",
                            "Idempotency-Key": "synthetic-run",
                        },
                        content=json.dumps(payload),
                    )
                    for replica in (a, b)
                )
            )
            assert [r.status_code for r in submitted] == [202, 202]
            (run_id,) = {r.json()["eval_run_id"] for r in submitted}
            async with running.db() as db:
                assert await db.scalar(sa.select(sa.func.count(EvalRun.id))) == 1
                assert await db.scalar(sa.select(Job.state)) == "queued"

            # Neither replica runs evaluations; only this process can.
            running.start("app.evaluation.worker")
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                done = await b.client.get(f"/v1/eval-runs/{run_id}", params=params)
                if done.json()["state"] == "completed":
                    break
                await asyncio.sleep(0.2)
            assert done.json()["state"] == "completed", done.text
            connections = await running.connections()
            assert connections.get("noinxtrace-runner", 0) <= 2
            print(f"connections with the runner: {connections}")

    asyncio.run(exercise())
