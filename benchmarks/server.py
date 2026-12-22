"""Mixed server load: ``python -m benchmarks.server --pg-bin <dir>``.

The API runs in this process behind an in-process ASGI transport (no sockets and
no HTTP parsing), against a throwaway PostgreSQL 16 cluster on loopback. The
load generator shares the process and its event loop. Arrivals follow a fixed
schedule and latency counts from the scheduled time, so a stall is not hidden.
"""

import argparse
import asyncio
import json
import logging
import os
import runpy
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from benchmarks import distributions, environment, stats, stops
from benchmarks.cluster import Cluster
from benchmarks.loopback import require_loopback

ROOT = environment.ROOT
SERVER = ROOT / "apps" / "server"
ORIGIN = "https://dashboard.test"
PROJECTS = 2
SPANS_PER_BATCH = 20
CASES = 20
MAX_OUTSTANDING = 64
# Requests per second for each stream.
SCENARIOS = {
    "steady": {"seconds": 60, "ingest": 5, "search": 4, "jobs": 0.5},
    "saturation": {"seconds": 30, "ingest": 40, "search": 20, "jobs": 0.5},
    "recovery": {
        "seconds": 60,
        "ingest": 5,
        "search": 4,
        "jobs": 0.5,
        # PostgreSQL stops without a checkpoint and starts again.
        "outage": (20, 30),
    },
}
# Raised so the quota does not decide the result; the other limits are defaults.
LIMITS = {
    "NOINXTRACE_INGEST_BURST": "1000",
    "NOINXTRACE_INGEST_REQUESTS_PER_MINUTE": "60000",
    "NOINXTRACE_INGEST_KEY_BURST": "1000",
    "NOINXTRACE_INGEST_KEY_REQUESTS_PER_MINUTE": "60000",
}


class Recorder:
    """Stands in for a pool's ``Duration`` and keeps every checkout wait."""

    def __init__(self, warmup: float = 0.0) -> None:
        self.samples: list[float] = []
        self.since = time.perf_counter() + warmup

    def observe(self, seconds: float) -> None:
        if time.perf_counter() >= self.since:
            self.samples.append(seconds)


def stored_payloads() -> list[tuple[str, str]]:
    """Input and output text per span, from the seeded distribution."""
    return [
        (texts[0], texts[-1][:512]) for _, texts in distributions.payloads(512, seed=32)
    ]


def make_batch(payloads, offset: int) -> dict:
    trace = str(uuid4())
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    spans = []
    for number in range(SPANS_PER_BATCH):
        text_in, text_out = payloads[(offset + number) % len(payloads)]
        spans.append(
            {
                "trace_id": trace,
                "span_id": str(uuid4()),
                "parent_span_id": None,
                "name": "synthetic-call",
                "kind": "model",
                "status": "success",
                "started_at": now,
                "duration_ns": 1000,
                "capture_policy_version": 1,
                "input": {"state": "captured", "value": text_in},
                "output": {"state": "captured", "value": text_out},
            }
        )
    return {"schema_version": 1, "batch_id": str(uuid4()), "spans": spans}


async def prepare_database(cluster: Cluster, database: str) -> str:
    """Create the benchmark database, migrate it and add the runtime role."""
    from sqlalchemy.ext.asyncio import create_async_engine

    admin = require_loopback(cluster.url("postgres", cluster.password, "postgres"))
    engine = create_async_engine(admin, isolation_level="AUTOCOMMIT")
    async with engine.connect() as conn:
        await conn.exec_driver_sql(f"CREATE DATABASE {database} TEMPLATE template0")
    await engine.dispose()
    owner = require_loopback(cluster.url("postgres", cluster.password, database))
    subprocess.run(  # noqa: ASYNC221 - nothing else is on the loop yet
        [sys.executable, "-B", "-m", "alembic", "upgrade", "head"],
        cwd=SERVER,
        env=os.environ | {"NOINXTRACE_DATABASE_URL": owner},
        check=True,
        capture_output=True,
        timeout=120,
    )
    grants = runpy.run_path(str(SERVER / "container-migrate.py"))["GRANTS"]
    password = secrets.token_hex(24)
    engine = create_async_engine(owner)
    async with engine.begin() as conn:
        await conn.exec_driver_sql(
            f"CREATE ROLE noinxtrace_runtime LOGIN PASSWORD '{password}'"
        )
        for grant in grants:
            await conn.exec_driver_sql(grant)
    await engine.dispose()
    os.environ["NOINXTRACE_DATABASE_URL"] = require_loopback(
        cluster.url("noinxtrace_runtime", password, database)
    )
    return owner


async def seed(owner_url: str, peppers) -> list[dict]:
    """One operator session and, per project, an ingest key and a job budget."""
    from app.core.ingest_keys import IngestKeyService
    from app.core.sessions import session_digest
    from app.db.models import (
        BrowserSession,
        Membership,
        Principal,
        Project,
        ProjectJobBudget,
    )
    from app.db.session import create_session_factory
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(owner_url)
    sessions = create_session_factory(engine)
    projects = []
    now = datetime.now(UTC)
    for number in range(PROJECTS):
        project, principal = uuid4(), uuid4()
        token = secrets.token_urlsafe(32)
        async with sessions.begin() as db:
            db.add(Project(id=project, name="Synthetic", search_text_enabled=True))
            db.add(
                Principal(
                    id=principal,
                    username=f"bench-{number}",
                    password_hash="$argon2id$unused",
                    created_at=now,
                )
            )
            await db.flush()
            db.add(
                Membership(
                    principal_id=principal,
                    project_id=project,
                    role="operator",
                    created_at=now,
                )
            )
            db.add(
                BrowserSession(
                    token_digest=session_digest(token),
                    principal_id=principal,
                    created_at=now,
                    last_seen_at=now,
                    expires_at=now + timedelta(hours=1),
                )
            )
            db.add(ProjectJobBudget(project_id=project, currency="USD", limit_units=0))
            issued = await IngestKeyService(peppers).create(db, project)
        projects.append({"id": str(project), "token": token, "key": issued.key})
    await engine.dispose()
    return projects


class Load:
    def __init__(self, app, projects, cookie_name) -> None:
        from app.core.sessions import csrf_token
        from httpx2 import ASGITransport, AsyncClient

        self.projects = projects
        transport = ASGITransport(app=app)
        self.ingest_client = AsyncClient(transport=transport, base_url=ORIGIN)
        for project in projects:
            client = AsyncClient(transport=transport, base_url=ORIGIN)
            client.cookies.set(cookie_name, project["token"])
            project["client"] = client
            project["headers"] = {
                "Origin": ORIGIN,
                "X-CSRF-Token": csrf_token(project["token"]),
            }
        self.payloads = stored_payloads()
        self.reset()

    def reset(self) -> None:
        self.events: list[tuple[str, float, float, str]] = []
        self.acked_ids: list[str] = []

    async def setup_jobs(self) -> None:
        for project in self.projects:
            scope = {"project_id": project["id"]}
            client, headers = project["client"], project["headers"]
            dataset = await client.post(
                "/v1/datasets",
                params=scope,
                headers=headers,
                json={"name": "Synthetic cases"},
            )
            dataset.raise_for_status()
            project["dataset"] = dataset.json()["dataset_id"]
            cases = [
                {
                    "provenance": "synthetic",
                    "input": {"question": f"case {number}"},
                    "expected_output": f"w{number:04d}",
                }
                for number in range(CASES)
            ]
            revision = await client.post(
                f"/v1/datasets/{project['dataset']}/revisions",
                params=scope,
                headers=headers,
                json={"version": 1, "cases": cases},
            )
            revision.raise_for_status()
            project["revision"] = revision.json()["revision_id"]

    async def ingest(self, number: int) -> str:
        project = self.projects[number % len(self.projects)]
        batch = make_batch(self.payloads, number * SPANS_PER_BATCH)
        response = await self.ingest_client.post(
            "/v1/ingest",
            headers={"Authorization": f"Bearer {project['key']}"},
            json=batch,
        )
        if response.status_code == 200:
            self.acked_ids.extend(span["span_id"] for span in batch["spans"])
        return str(response.status_code)

    async def search(self, number: int) -> str:
        project = self.projects[number % len(self.projects)]
        response = await project["client"].post(
            "/v1/traces/search",
            params={"project_id": project["id"]},
            headers=project["headers"],
            json={"terms": [f"w{number % 50:04d}"]},
        )
        return str(response.status_code)

    async def submit(self, number: int):
        """Queue one regression run."""
        project = self.projects[number % len(self.projects)]
        return await project["client"].post(
            "/v1/eval-runs",
            params={"project_id": project["id"]},
            headers=project["headers"] | {"Idempotency-Key": uuid4().hex},
            json={
                "dataset_id": project["dataset"],
                "revision_id": project["revision"],
                "candidate": {
                    "label": "bench",
                    "outputs": [
                        {"position": position, "output": f"w{position - 1:04d}"}
                        for position in range(1, CASES + 1)
                    ],
                },
                "evaluators": [{"version": 1, "kind": "exact_match"}],
            },
        )

    async def state(self, number: int, run: str) -> str | None:
        project = self.projects[number % len(self.projects)]
        response = await project["client"].get(
            f"/v1/eval-runs/{run}", params={"project_id": project["id"]}
        )
        return response.json()["state"] if response.status_code == 200 else None

    async def jobs(self, number: int) -> str:
        """Submit a regression run and wait for it to finish."""
        started = time.perf_counter()
        response = await self.submit(number)
        if response.status_code != 202:
            return str(response.status_code)
        run = response.json()["eval_run_id"]
        while time.perf_counter() - started < 15:
            await asyncio.sleep(0.1)
            if await self.state(number, run) == "completed":
                return "200"
        return "unfinished"


class Run:
    """One scenario: scheduled arrivals, stop checks and an optional outage."""

    def __init__(self, load: Load, cluster: Cluster, plan: dict, warmup: float) -> None:
        self.load, self.cluster, self.plan = load, cluster, plan
        self.warmup = warmup
        self.cancelled = 0
        self.tasks: set[asyncio.Task] = set()
        self.shed = Counter()
        self.stop_reason: str | None = None
        self.outage: dict = {}
        self.peak_rss = 0

    async def _call(self, name: str, number: int, due: float) -> None:
        try:
            outcome = await asyncio.wait_for(getattr(self.load, name)(number), 20)
        except TimeoutError:
            outcome = "timeout"
        except Exception as error:  # noqa: BLE001 - counted, never printed
            outcome = type(error).__name__
        now = time.perf_counter() - self.start
        self.load.events.append((name, due, now - due, outcome))

    async def _stream(self, name: str) -> None:
        rate = self.plan[name]
        number = 0
        while self.stop_reason is None and number / rate < self.plan["seconds"]:
            due = number / rate
            pause = self.start + due - time.perf_counter()
            if pause > 0:
                await asyncio.sleep(pause)
            if sum(1 for t in self.tasks if t.get_name() == name) >= MAX_OUTSTANDING:
                self.shed[name] += due >= self.warmup
            else:
                task = asyncio.create_task(self._call(name, number, due), name=name)
                self.tasks.add(task)
                task.add_done_callback(self.tasks.discard)
            number += 1

    async def _watch(self, database_size) -> None:
        conditions = stops.StopConditions(
            max_seconds=self.plan["seconds"] + 30,
            # An outage is meant to fail requests.
            max_error_rate=None if "outage" in self.plan else 0.9,
        )
        while True:
            rss = environment.memory()[0]
            self.peak_rss = max(self.peak_rss, rss)
            size = 0
            with suppress(Exception):
                size = await asyncio.wait_for(database_size(), 2)
            errors = sum(1 for event in self.load.events if event[3] != "200")
            reason = conditions.check(
                elapsed=time.perf_counter() - self.start,
                rss=rss,
                free_disk=shutil.disk_usage(self.cluster.directory).free,
                database=size,
                attempts=len(self.load.events),
                errors=errors,
            )
            if reason:
                self.stop_reason = reason
                return
            await asyncio.sleep(1)

    async def _interrupt(self) -> None:
        down, up = self.plan["outage"]
        await asyncio.sleep(down)
        self.outage["down_at"] = time.perf_counter() - self.start
        await asyncio.to_thread(self.cluster.stop, "immediate")
        await asyncio.sleep(up - down)
        begin = time.perf_counter()
        self.outage["start_at"] = begin - self.start
        await asyncio.to_thread(self.cluster.start)
        self.outage["postgres_start_seconds"] = round(time.perf_counter() - begin, 2)

    async def execute(self, database_size) -> None:
        self.start = time.perf_counter()
        watcher = asyncio.create_task(self._watch(database_size))
        extra = []
        if "outage" in self.plan:
            extra.append(asyncio.create_task(self._interrupt()))
        await asyncio.gather(
            *(self._stream(name) for name in ("ingest", "search", "jobs")), *extra
        )
        if self.tasks:
            _, pending = await asyncio.wait(set(self.tasks), timeout=30)
            self.cancelled = len(pending)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        watcher.cancel()
        with suppress(asyncio.CancelledError):
            await watcher
        self.seconds = time.perf_counter() - self.start


async def stranded_job(load: Load, cluster: Cluster, idle: float) -> dict:
    """Cut the database right after accepting a run, then only wait and read."""
    for attempt in range(5):
        response = await load.submit(attempt)
        if response.status_code != 202:
            continue
        run = response.json()["eval_run_id"]
        await asyncio.to_thread(cluster.stop, "immediate")
        await asyncio.to_thread(cluster.start)
        await asyncio.sleep(idle)
        state = None
        for _ in range(10):  # the first reads can still hit dead pooled connections
            state = await load.state(attempt, run)
            if state:
                break
        if state != "completed":
            return {"attempt": attempt + 1, "idle_seconds": idle, "state": state}
    return {"attempt": 5, "idle_seconds": idle, "state": "completed"}


async def settle_jobs(query) -> int:
    """Wait up to 60 s for the runner to finish; return what is still pending."""
    for _ in range(60):
        pending = (
            await query(
                "SELECT count(*) FROM public.jobs "
                "WHERE state IN ('queued', 'leased', 'dispatching')"
            )
        )[0][0]
        if not pending:
            break
        await asyncio.sleep(1)
    return pending


def summarize_streams(events, warmup: float, shed: Counter, seconds: float) -> dict:
    result = {}
    for name in ("ingest", "search", "jobs"):
        kept = [event for event in events if event[0] == name and event[1] >= warmup]
        good = [event[2] for event in kept if event[3] == "200"]
        result[name] = {
            "attempts": len(kept),
            "succeeded": len(good),
            "outcomes": dict(Counter(event[3] for event in kept)),
            "shed_by_generator": shed[name],
            "succeeded_per_second": round(len(good) / max(seconds - warmup, 1), 2),
            "latency_ms": stats.summarize(good, scale=0.001),
        }
    return result


def recovery_report(events, outage: dict, warmup: float) -> dict:
    """Time from the database start until requests behave as before the outage."""
    down, up = outage["down_at"], outage["start_at"]
    before = [
        e[2]
        for e in events
        if e[0] == "ingest" and e[3] == "200" and e[1] >= warmup and e[1] + e[2] < down
    ]
    # Without a success before the outage there is no normal to return to.
    limit = 2 * stats.percentile(before, 95) if before else 0.0
    ingest = sorted((e for e in events if e[0] == "ingest"), key=lambda e: e[1])
    completions = [e[1] + e[2] for e in ingest if e[3] == "200" and e[1] + e[2] >= up]
    ordered = [e for e in ingest if e[1] >= up]
    normal = None
    for index, event in enumerate(ordered if before else []):
        if event[1] + 5 > ingest[-1][1]:
            break
        window = [e for e in ordered[index:] if e[1] < event[1] + 5]
        if all(e[3] == "200" and e[2] <= limit for e in window):
            normal = event[1] + event[2]
            break
    return {
        "outage_seconds": round(up - down, 1),
        "postgres_start_seconds": outage["postgres_start_seconds"],
        "seconds_to_first_success": round(min(completions) - up, 2)
        if completions
        else None,
        "seconds_to_normal": None if normal is None else round(normal - up, 2),
        "normal_means": f"5 s of successes, each under {round(limit * 1000)} ms",
        "failed_from_outage_on": dict(
            Counter(
                f"{e[0]}:{e[3]}"
                for e in events
                if e[1] + e[2] >= down and e[3] != "200"
            )
        ),
    }


async def bench(args, cluster: Cluster) -> dict:
    database = f"noinxtrace_bench_{uuid4().hex}"
    os.environ.update(LIMITS)
    os.environ["NOINXTRACE_ALLOWED_ORIGINS"] = ORIGIN
    os.environ["NOINXTRACE_INGEST_KEY_PEPPER"] = secrets.token_urlsafe(32)
    owner_url = await prepare_database(cluster, database)

    import app as server_package
    import sqlalchemy as sa
    from app.core.ingest_keys import load_peppers
    from app.main import create_app
    from sqlalchemy import pool as pools
    from sqlalchemy.ext.asyncio import create_async_engine

    if not Path(server_package.__file__).resolve().is_relative_to(SERVER):
        raise RuntimeError("the imported server is not the one in this checkout")

    peppers = load_peppers()
    projects = await seed(owner_url, peppers)
    owner = create_async_engine(owner_url, poolclass=pools.NullPool)

    async def query(statement: str):
        async with owner.connect() as conn:
            return (await conn.execute(sa.text(statement))).all()

    async def database_size() -> int:
        return (await query("SELECT pg_database_size(current_database())"))[0][0]

    async def sizes() -> dict:
        return {
            "database": await database_size(),
            "wal": int((await query("SELECT sum(size) FROM pg_ls_waldir()"))[0][0]),
            "spans": (await query("SELECT count(*) FROM public.spans"))[0][0],
        }

    app = create_app()
    results = {}
    async with app.router.lifespan_context(app):
        request_pool = app.state.metrics._engine.pool
        slot_pool = app.state.admission_sessions.kw["bind"].pool
        load = Load(app, projects, app.state.context.settings.session_cookie_name)
        await load.setup_jobs()
        postgres = (await query("SHOW server_version"))[0][0]
        for name in args.scenarios:
            plan = dict(SCENARIOS[name])
            if args.quick:
                plan["seconds"] = 12
                if "outage" in plan:
                    plan["outage"] = (4, 6)
            warmup = 2.0 if args.quick else 5.0
            load.reset()
            waits = {
                "request_pool": Recorder(warmup),
                "slot_pool": Recorder(warmup),
            }
            request_pool.wait, slot_pool.wait = waits.values()
            before = await sizes()
            cpu = time.process_time()
            run = Run(load, cluster, plan, warmup)
            await run.execute(database_size)
            cpu = time.process_time() - cpu
            after = await sizes()
            stored = {
                row[0] for row in await query("SELECT span_id::text FROM public.spans")
            }
            jobs = await query(
                "SELECT state, count(*) FROM public.jobs GROUP BY state ORDER BY state"
            )
            unsettled = await settle_jobs(query)
            new_spans = after["spans"] - before["spans"]
            grown = after["database"] - before["database"]
            result = {
                "plan": plan,
                "warmup_seconds": warmup,
                "seconds": round(run.seconds, 1),
                "stopped_by": run.stop_reason,
                "requests_cancelled": run.cancelled,
                "streams": summarize_streams(
                    load.events, warmup, run.shed, run.seconds
                ),
                "pool_wait_ms": {
                    key: stats.summarize(value.samples, scale=0.001)
                    for key, value in waits.items()
                },
                "cpu_cores_used": round(cpu / run.seconds, 2),
                "peak_rss_mib": round(run.peak_rss / 1024**2, 1),
                "acked_spans": len(load.acked_ids),
                "stored_spans_added": new_spans,
                "acked_spans_missing": len(set(load.acked_ids) - stored),
                "database_growth_mib": round(grown / 1024**2, 1),
                "bytes_per_span": round(grown / new_spans) if new_spans else None,
                "wal_mib": {
                    "before": round(before["wal"] / 1024**2, 1),
                    "after": round(after["wal"] / 1024**2, 1),
                },
                "job_states_cumulative": dict(tuple(row) for row in jobs),
                "jobs_unsettled_after_60s": unsettled,
            }
            if "outage" in plan and "start_at" in run.outage:
                result["recovery"] = recovery_report(load.events, run.outage, warmup)
                result["stranded_job"] = await stranded_job(
                    load, cluster, 5 if args.quick else args.stranded_idle
                )
            results[name] = result
            print(json.dumps({name: result}), file=sys.stderr)
        settings = app.state.context.settings
        limits = {
            "ingest_max_in_flight": settings.ingest_limits.max_in_flight,
            "search_per_project": settings.read_limits.search_per_project,
            "request_pool": "5 + 10 overflow",
            "quota_env": LIMITS,
        }
    await owner.dispose()
    return {
        "environment": environment.capture() | {"postgresql": postgres},
        "seed": distributions.SEED,
        "limits": limits,
        "scenarios": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pg-bin", help="directory of PostgreSQL 16 binaries")
    parser.add_argument("--quick", action="store_true", help="12 s scenarios, smoke")
    parser.add_argument("--repetitions", type=int, default=3, choices=range(1, 6))
    parser.add_argument(
        "--scenarios", nargs="+", choices=SCENARIOS, default=list(SCENARIOS)
    )
    parser.add_argument(
        "--stranded-idle",
        type=int,
        default=15,
        help="seconds to only read after cutting the database under a new run",
    )
    parser.add_argument("--out", type=Path, help="JSON file outside the repository")
    args = parser.parse_args()
    sys.path.insert(0, str(SERVER))
    logging.disable(logging.CRITICAL)  # tracebacks of the outage would drown output
    runs = []
    for _ in range(1 if args.quick else args.repetitions):
        # A new cluster per repetition, so none inherits the previous data.
        with Cluster(args.pg_bin) as cluster:
            runs.append(asyncio.run(bench(args, cluster)))
    result = runs[0] | {
        "scenarios": {
            name: {
                "spread": {
                    f"{stream}_{figure}_ms": stats.spread(
                        [
                            run["scenarios"][name]["streams"][stream]["latency_ms"][
                                figure
                            ]
                            for run in runs
                        ]
                    )
                    for stream in ("ingest", "search")
                    for figure in ("p50", "p95")
                },
                "runs": [run["scenarios"][name] for run in runs],
            }
            for name in args.scenarios
        }
    }
    out = args.out or Path(tempfile.gettempdir()) / "noinxtrace-bench-server.json"
    out.write_text(json.dumps(result, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
