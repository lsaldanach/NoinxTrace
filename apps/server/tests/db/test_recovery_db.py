"""Backup, isolated restore and failed upgrade with real pg_dump and pg_restore.

Every database here is created and dropped by the test. The restore follows the
order in docs/HARDENING.md section 3.4, without Compose and without encryption.
``NOINXTRACE_PG_BIN`` names the directory of the PostgreSQL 16 client tools and
``NOINXTRACE_RECOVERY_SPANS`` sets the volume of a measured run.
"""

import asyncio
import hashlib
import os
import runpy
import shutil
import subprocess
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.api.v1.judge import _case_key
from app.cli import main
from app.core.ingest_keys import IngestKeyService, InvalidIngestKey
from app.core.sessions import csrf_token, session_digest
from app.db.models import (
    BrowserSession,
    Job,
    Price,
    Project,
    ProjectJobBudget,
)
from app.db.session import create_session_factory
from app.ingest.storage import commit_batch
from app.ingest.validation import Batch
from app.jobs.service import JobIntent, JobService
from app.main import create_app
from app.read.cursors import utc_text
from tests.db.test_eval_runs_db import (
    ORIGIN,
    ROOT,
    TOKENS,
    body,
    capture_case,
    dashboard,
    headers,
    make_revision,
    run_one,
    scope,
    submit,
    synthetic,
)
from tests.db.test_judge_db import MODEL, FakeJudge

SERVER = Path(__file__).resolve().parents[2]
ROLE_SECRET = "synthetic-recovery-role"


def missing_tool(reason):
    # CI must run the rehearsal: a skip there would pass unnoticed.
    if os.environ.get("CI"):
        pytest.fail(reason)
    pytest.skip(reason)


def pg_tool(name):
    directory = os.environ.get("NOINXTRACE_PG_BIN")
    if directory:
        path = shutil.which(name, path=directory)
    else:
        path = shutil.which(name, path="/usr/lib/postgresql/16/bin") or shutil.which(
            name
        )
    if path is None:
        missing_tool(f"{name} 16 not found; set NOINXTRACE_PG_BIN")
    version = subprocess.run(
        [path, "--version"], capture_output=True, text=True, check=True, timeout=30
    ).stdout
    # A newer pg_dump writes settings that a 16 server rejects on restore.
    if " 16." not in version:
        missing_tool(f"{name} is not version 16; set NOINXTRACE_PG_BIN")
    return path


def run_tool(url, name, *arguments):
    subprocess.run(
        [
            pg_tool(name),
            "--no-password",
            f"--host={url.host}",
            f"--port={url.port or 5432}",
            f"--username={url.username}",
            *arguments,
        ],
        env=os.environ | {"PGPASSWORD": url.password or ""},
        check=True,
        capture_output=True,
        timeout=180,
    )


def dump(url, path):
    run_tool(
        url,
        "pg_dump",
        f"--dbname={url.database}",
        "--format=custom",
        "--no-owner",
        "--no-acl",
        f"--file={path}",
    )
    return hashlib.sha256(path.read_bytes()).hexdigest()


def restore(url, path, owner):
    run_tool(
        url,
        "pg_restore",
        f"--dbname={url.database}",
        "--single-transaction",
        "--exit-on-error",
        "--no-owner",
        "--no-acl",
        f"--role={owner}",
        str(path),
    )


@asynccontextmanager
async def engine_for(url, **options):
    engine = create_async_engine(url, hide_parameters=True, **options)
    try:
        yield engine
    finally:
        await engine.dispose()


async def execute(url, *statements, autocommit=False):
    options = {"isolation_level": "AUTOCOMMIT"} if autocommit else {}
    async with engine_for(url, **options) as engine, engine.begin() as connection:
        for statement in statements:
            await connection.exec_driver_sql(statement)


async def fetch(url, statement):
    async with engine_for(url) as engine, engine.connect() as connection:
        return [tuple(row) for row in await connection.exec_driver_sql(statement)]


class Cluster:
    """Disposable databases with the owner and runtime roles of the stack."""

    def __init__(self, server_url):
        self.server = server_url
        suffix = uuid4().hex[:12]
        self.owner = f"recovery_owner_{suffix}"
        self.runtime = f"recovery_runtime_{suffix}"
        self.databases = []

    def __enter__(self):
        statements = [
            f"CREATE ROLE {role} LOGIN NOINHERIT PASSWORD '{ROLE_SECRET}'"
            for role in (self.owner, self.runtime)
        ]
        asyncio.run(execute(self.server, *statements, autocommit=True))
        return self

    def __exit__(self, *_):
        statements = [f"DROP DATABASE {name}" for name in self.databases]
        statements += [f"DROP ROLE {role}" for role in (self.runtime, self.owner)]
        asyncio.run(execute(self.server, *statements, autocommit=True))

    def create(self):
        """An empty database as compose/00-roles.sh leaves it."""
        name = f"noinxtrace_recovery_{uuid4().hex}"
        asyncio.run(
            execute(
                self.server,
                f"CREATE DATABASE {name} OWNER {self.owner} TEMPLATE template0",
                autocommit=True,
            )
        )
        self.databases.append(name)
        asyncio.run(
            execute(
                self.server,
                f"REVOKE CONNECT, TEMPORARY ON DATABASE {name} FROM PUBLIC",
                f"GRANT CONNECT ON DATABASE {name} TO {self.runtime}",
                autocommit=True,
            )
        )
        return self.server.set(database=name)

    def as_owner(self, url):
        return url.set(username=self.owner, password=ROLE_SECRET)

    def as_runtime(self, url):
        return url.set(username=self.runtime, password=ROLE_SECRET)

    def connect_right(self, url, verb):
        direction = "TO" if verb == "GRANT" else "FROM"
        asyncio.run(
            execute(
                self.server,
                f"{verb} CONNECT ON DATABASE {url.database} {direction} {self.runtime}",
                autocommit=True,
            )
        )

    def migrate(self, url, monkeypatch, alembic_config, revision="head"):
        """What container-migrate.py does, with this cluster's role names."""
        monkeypatch.setenv(
            "NOINXTRACE_DATABASE_URL",
            self.as_owner(url).render_as_string(hide_password=False),
        )
        command.upgrade(alembic_config, revision)
        if revision == "head":
            grants = runpy.run_path(str(SERVER / "container-migrate.py"))["GRANTS"]
            asyncio.run(
                execute(
                    self.as_owner(url),
                    *(g.replace("noinxtrace_runtime", self.runtime) for g in grants),
                )
            )


@pytest.fixture
def cluster(test_server_url):
    with Cluster(test_server_url) as value:
        yield value


TABLES = (
    "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename"
)
# Owners and privileges of every relation, column and function. No explicit
# list means the default one, so both spell the same privileges.
PRIVILEGES = """
    SELECT 'relation', c.oid::regclass::text, pg_get_userbyid(c.relowner),
        coalesce(c.relacl, acldefault(
            CASE c.relkind WHEN 'S' THEN 's'::"char" ELSE 'r'::"char" END,
            c.relowner))::text
    FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace
    UNION ALL
    SELECT 'column', a.attrelid::regclass::text || '.' || a.attname, '', a.attacl::text
    FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
    WHERE c.relnamespace = 'public'::regnamespace AND a.attacl IS NOT NULL
    UNION ALL
    SELECT 'function', p.oid::regprocedure::text, pg_get_userbyid(p.proowner),
        coalesce(p.proacl, acldefault('f', p.proowner))::text
    FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace
    ORDER BY 1, 2
"""


def contents(url):
    """Row count and content digest of every table, plus the schema revision."""
    found = {}
    for (table,) in asyncio.run(fetch(url, TABLES)):
        found[table] = asyncio.run(
            fetch(
                url,
                f"SELECT count(*), md5(coalesce(string_agg(t::text, chr(10) "
                f"ORDER BY t::text), '')) FROM public.{table} t",
            )
        )[0]
    found["revision"] = asyncio.run(
        fetch(url, "SELECT version_num FROM alembic_version")
    )
    return found


def privileges(url):
    # A grant list has no meaningful order.
    return [
        (*row[:3], sorted(row[3].strip("{}").split(",")) if row[3] else None)
        for row in asyncio.run(fetch(url, PRIVILEGES))
    ]


def synthetic_span(trace_id):
    return {
        "trace_id": str(trace_id),
        "span_id": str(uuid4()),
        "parent_span_id": None,
        "started_at": utc_text(datetime.now(UTC)),
        "name": "Synthetic step",
        "kind": "model",
        "status": "success",
        "duration_ns": 1,
        "capture_policy_version": 1,
        "input": {"state": "captured", "value": "synthetic prompt " * 20},
        "output": {"state": "captured", "value": "synthetic answer " * 20},
    }


async def authorize_all(db, intent):
    return True


async def seed(url, settings, peppers, bulk):
    """Traces, a dataset, an evaluation, keys and a job in every state."""
    data = {}
    async with dashboard(url, settings, peppers) as env:
        home = env.projects["home"]
        capture = await capture_case(env, home)
        dataset, revision = await make_revision(env, home, capture, synthetic("a"))
        payload = body(dataset, revision, {1: "captured answer", 2: "a"})
        kept_run = await run_one(env, home, payload, "settled-run-0001")
        # A judged run whose capture trace is deleted after the backup.
        doomed_capture = await capture_case(env, home, "doomed answer")
        other, other_revision = await make_revision(env, home, doomed_capture)
        other_payload = body(other, other_revision, {1: "doomed answer"})
        doomed_run = await run_one(env, home, other_payload, "doomed-run-0001")
        async with env.owner.begin() as db:
            db.add(
                Price(
                    id=uuid4(),
                    provider="openai",
                    model=MODEL,
                    version="fixture-v1",
                    currency="USD",
                    input_per_million=20,
                    output_per_million=25,
                    effective_from=datetime.now(UTC) - timedelta(days=1),
                )
            )
            await db.execute(
                sa.update(ProjectJobBudget)
                .where(ProjectJobBudget.project_id == home)
                .values(limit_units=1000)
            )
            await db.execute(
                sa.update(Project).where(Project.id == home).values(judge_model=MODEL)
            )
        env.app.state.replay_gateway = FakeJudge()
        for name, run, candidate in (
            ("kept", kept_run, payload["candidate"]),
            ("doomed", doomed_run, other_payload["candidate"]),
        ):
            judged = await env.client.post(
                f"{ROOT}/{run['eval_run_id']}/judgements",
                params=scope(home),
                headers=headers(**{"Idempotency-Key": f"judged-{name}-0001"}),
                json={"position": 1, "rubric_version": 1, "candidate": candidate},
            )
            assert judged.status_code == 202, judged.text
            assert judged.json()["state"] == "succeeded"
        data.update(
            kept_run=kept_run["eval_run_id"],
            doomed_run=doomed_run["eval_run_id"],
            candidate=payload["candidate"],
            doomed_capture=doomed_capture["source_trace_id"],
        )
        queued_run = await submit(env, home, payload, "queued-run-0001")
        assert queued_run.status_code == 202, queued_run.text
        data["doomed"], data["kept"] = uuid4(), uuid4()
        for trace_id in (data["doomed"], data["kept"]):
            await commit_batch(
                env.owner,
                home,
                Batch(str(uuid4()), [synthetic_span(trace_id)]),
            )
        for start in range(0, bulk, 100):
            spans = [synthetic_span(uuid4()) for _ in range(min(100, bulk - start))]
            await commit_batch(env.owner, home, Batch(str(uuid4()), spans))

        service = IngestKeyService(peppers)
        async with env.owner.begin() as db:
            for name in ("revoked_later", "live"):
                issued = await service.create(db, home)
                data[name] = (issued.key, issued.info.public_id)
            await db.execute(
                sa.update(Project).where(Project.id == home).values(replay_enabled=True)
            )

        jobs = JobService(env.owner, authorize=authorize_all)

        def intent(name):
            return JobIntent(
                home,
                env.ids["actor"],
                "replay",
                uuid4(),
                uuid4(),
                hashlib.sha256(name.encode()).digest(),
                "USD",
                70,
            )

        async def dispatched(name):
            job_id, lease = await jobs.dispatch_once(
                intent(name), name, dispatch_guard=sa.true
            )
            return job_id, lease

        job_ids, leases = {}, {}
        job_ids["succeeded"], lease = await dispatched("succeeded")
        assert await jobs.complete(lease, actual_units=30)
        job_ids["uncertain"], lease = await dispatched("uncertain")
        assert await jobs.mark_uncertain(lease)
        job_ids["dispatching"], leases["dispatching"] = await dispatched("dispatching")
        data["leased_intent"] = intent("leased")
        job_ids["leased"] = await jobs.enqueue(data["leased_intent"], "leased")
        leases["leased"], _ = await jobs.claim(home, operation="replay")
        job_ids["queued"] = await jobs.enqueue(intent("queued"), "queued")

        # Judge jobs in every unfinished state, on case 2 of the kept run. The
        # queued one has a zero ceiling, as a zero price gives.
        kept = UUID(data["kept_run"])

        def judge_intent(name, ceiling):
            return JobIntent(
                home,
                env.ids["actor"],
                "judge",
                kept,
                _case_key(kept, 2),
                hashlib.sha256(name.encode()).digest(),
                "USD",
                ceiling,
            )

        (
            job_ids["judge dispatching"],
            leases["judge dispatching"],
        ) = await jobs.dispatch_once(
            judge_intent("judge dispatching", 7),
            "judge-dispatching",
            dispatch_guard=sa.true,
        )
        job_ids["judge leased"] = await jobs.enqueue(
            judge_intent("judge leased", 5), "judge-leased"
        )
        leases["judge leased"], _ = await jobs.claim(home, operation="judge")
        job_ids["judge queued"] = await jobs.enqueue(
            judge_intent("judge queued", 0), "judge-queued"
        )
        data.update(
            home=home,
            actor=env.ids["actor"],
            admin=env.ids["admin"],
            jobs=job_ids,
            leases=leases,
        )
    return data


async def change_after_backup(url, settings, peppers, data):
    """The source moves on: a deletion, a revocation and spent work."""
    async with engine_for(url) as engine:
        sessions = create_session_factory(engine)
        app = create_app(settings=settings, peppers=peppers, session_factory=sessions)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url=ORIGIN
        ) as client:
            client.cookies.set(settings.session_cookie_name, TOKENS["admin"])
            deleted = await client.delete(
                f"/v1/projects/{data['home']}/traces/{data['doomed']}",
                headers=headers("admin"),
            )
            assert deleted.status_code == 202, deleted.text
            captured = await client.delete(
                f"/v1/projects/{data['home']}/traces/{data['doomed_capture']}",
                headers=headers("admin"),
            )
            assert captured.status_code == 202, captured.text
        async with sessions.begin() as db:
            await IngestKeyService(peppers).revoke(
                db, data["home"], data["revoked_later"][1]
            )


async def work_queue(url, home, operation):
    """A worker on a copy. Returns how often it would call the provider."""
    calls = 0
    later = datetime.now(UTC) + timedelta(hours=1)
    async with engine_for(url) as engine:
        jobs = JobService(
            create_session_factory(engine),
            authorize=authorize_all,
            clock=lambda: later,
        )
        while claimed := await jobs.claim(home, operation=operation):
            lease, _ = claimed
            if await jobs.begin_dispatch(lease):
                calls += 1
                await jobs.complete(lease, actual_units=0)
    return calls


async def check_stale_work(url, data):
    later = datetime.now(UTC) + timedelta(hours=1)
    async with engine_for(url) as engine:
        sessions = create_session_factory(engine)
        jobs = JobService(sessions, authorize=authorize_all)
        # Leases handed out before the backup no longer authorize anything.
        for lease in data["leases"].values():
            assert not await jobs.begin_dispatch(lease)
            assert not await jobs.complete(lease, actual_units=0)
        # Repeating a request returns the held job without a send.
        again = JobService(sessions, authorize=authorize_all, clock=lambda: later)
        intent = data["leased_intent"]
        job_id, lease = await again.dispatch_once(
            intent, "leased", dispatch_guard=sa.true
        )
        assert job_id == data["jobs"]["leased"] and lease is None
        async with sessions() as db:
            states = dict((await db.execute(sa.select(Job.id, Job.state))).all())
            budget = await db.get(ProjectJobBudget, data["home"])
            offline = await db.scalars(
                sa.select(Job.state)
                .where(Job.operation == "evaluation")
                .order_by(Job.state)
            )
            # Offline evaluations cannot reach a provider and stay runnable.
            assert list(offline) == ["queued", "succeeded"]
            assert not await db.scalar(
                sa.select(sa.func.bool_or(Project.replay_enabled))
            )
            assert set(await db.scalars(sa.select(Project.judge_model))) == {None}
    assert {name: states[job] for name, job in data["jobs"].items()} == {
        "succeeded": "succeeded",
        "uncertain": "uncertain",
        "dispatching": "uncertain",
        "leased": "uncertain",
        "queued": "uncertain",
        "judge dispatching": "uncertain",
        "judge leased": "uncertain",
        "judge queued": "uncertain",
    }
    # Held jobs keep their reservation (four replays of 70, judges of 7, 5 and
    # 0). Spent: 30 for the replay and 1 for each of the two judge calls.
    assert (budget.held_units, budget.spent_units) == (292, 32)


async def check_reads(url, owner_url, settings, peppers, data):
    """Through the runtime role, as the API sees the reconciled copy."""
    token = "D" * 43
    async with engine_for(url) as engine:
        sessions = create_session_factory(engine)
        service = IngestKeyService(peppers)
        async with sessions.begin() as db:
            now = datetime.now(UTC)
            db.add(
                BrowserSession(
                    token_digest=session_digest(token),
                    principal_id=data["actor"],
                    created_at=now,
                    last_seen_at=now,
                    expires_at=now + timedelta(days=1),
                )
            )
        async with sessions.begin() as db:
            await service.verify(db, data["live"][0])
        with pytest.raises(InvalidIngestKey):
            async with sessions.begin() as db:
                await service.verify(db, data["revoked_later"][0])
        app = create_app(settings=settings, peppers=peppers, session_factory=sessions)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url=ORIGIN
        ) as client:

            async def get(trace_id, cookie):
                client.cookies.set(settings.session_cookie_name, cookie)
                response = await client.get(
                    f"/v1/traces/{trace_id}", params={"project_id": str(data["home"])}
                )
                return response.status_code

            for old in TOKENS.values():
                assert await get(data["kept"], old) == 401
            assert await get(data["kept"], token) == 200
            assert await get(data["doomed"], token) == 404

            # The owner approves judging again: a held case is still not resent.
            fake = app.state.replay_gateway = FakeJudge()
            path = f"{ROOT}/{data['kept_run']}/judgements"

            async def judge(position):
                client.cookies.set(settings.session_cookie_name, token)
                return await client.post(
                    path,
                    params=scope(data["home"]),
                    headers={
                        "Origin": ORIGIN,
                        "X-CSRF-Token": csrf_token(token),
                        "Idempotency-Key": f"after-restore-{position}",
                    },
                    json={
                        "position": position,
                        "rubric_version": 1,
                        "candidate": data["candidate"],
                    },
                )

            assert (await judge(2)).status_code == 404
            async with engine_for(owner_url) as owner, owner.begin() as connection:
                await connection.execute(
                    sa.update(Project)
                    .where(Project.id == data["home"])
                    .values(judge_model=MODEL)
                )
            assert (await judge(2)).status_code == 409
            assert fake.calls == []
            listed = await client.get(path, params=scope(data["home"]))
            states = sorted(j["state"] for j in listed.json()["judgements"])
            assert states == ["succeeded"] + ["uncertain"] * 3


async def refused(url, statement):
    with pytest.raises(DBAPIError) as error:
        await execute(url, statement)
    assert error.value.orig.sqlstate == "42501", statement


def test_backup_restores_into_isolation_and_reconciles_what_changed_since(
    cluster, monkeypatch, alembic_config, auth_settings, peppers, tmp_path, capsys
):
    bulk = int(os.environ.get("NOINXTRACE_RECOVERY_SPANS", "200"))
    settings = auth_settings()
    pg_tool("pg_dump")
    source = cluster.create()
    cluster.migrate(source, monkeypatch, alembic_config)
    data = asyncio.run(seed(source, settings, peppers, bulk))

    archive = tmp_path / "dump"
    manifest = contents(source)
    expected_privileges = privileges(source)
    started = time.perf_counter()
    checksum = dump(source, archive)
    dump_seconds = time.perf_counter() - started
    size = asyncio.run(fetch(source, "SELECT pg_database_size(current_database())"))[0][
        0
    ]
    asyncio.run(change_after_backup(source, settings, peppers, data))

    # Recovery: a new database that the runtime cannot reach.
    target = cluster.create()
    started = time.perf_counter()
    cluster.connect_right(target, "REVOKE")
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == checksum
    restore(target, archive, cluster.owner)
    restore_seconds = time.perf_counter() - started
    cluster.migrate(target, monkeypatch, alembic_config)
    assert contents(target) == manifest
    assert privileges(target) == expected_privileges
    assert asyncio.run(
        fetch(target, "SELECT count(*) FROM pg_constraint WHERE NOT convalidated")
    ) == [(0,)]
    # The deleted trace is back in the copy, and the API role cannot read it.
    doomed = f"SELECT count(*) FROM spans WHERE trace_id = '{data['doomed']}'"
    assert asyncio.run(fetch(target, doomed)) == [(1,)]
    judged = "SELECT run_id::text FROM eval_judgements ORDER BY 1"
    assert asyncio.run(fetch(target, judged)) == sorted(
        [(data["kept_run"],), (data["doomed_run"],)]
    )
    with pytest.raises(DBAPIError) as locked_out:
        asyncio.run(fetch(cluster.as_runtime(target), doomed))
    assert locked_out.value.orig.sqlstate == "42501"

    capsys.readouterr()
    asyncio.run(execute(cluster.as_owner(target), "DELETE FROM public.sessions"))
    project = str(data["home"])
    assert main(["quarantine-outbound", "--apply"]) == 0
    held = capsys.readouterr().out
    assert "Held 6 unfinished jobs" in held
    assert "replay off for 1 projects and judging off for 1 projects" in held
    revoke = ["revoke-key", "--project-id", project, "--apply", "--public-id"]
    capsys.readouterr()
    for _ in range(2):
        assert main([*revoke, data["revoked_later"][1]]) == 0
    logged = capsys.readouterr()
    assert logged.out.count("Key revoked.") == 2
    # The event is logged once, with a short prefix only.
    assert logged.err.count("ingest key revoked phase=pre_commit") == 1
    assert data["revoked_later"][1] not in logged.err
    assert main([*revoke, "0" * 32]) == 0
    assert "no such key" in capsys.readouterr().out
    for trace_id in (data["doomed"], data["doomed_capture"]):
        marker = ["--project-id", project, "--trace-id", str(trace_id), "--apply"]
        assert main(["reconcile-deletion", *marker]) == 0
    sweep = ["--project-id", project, "--class", "deletions", "--batches", "10000"]
    assert main(["retention", *sweep, "--apply"]) == 0
    assert "Idle." in capsys.readouterr().out
    assert asyncio.run(fetch(target, doomed)) == [(0,)]
    # The verdict derived from the deleted capture goes with its run.
    assert asyncio.run(fetch(target, judged)) == [(data["kept_run"],)]

    cluster.connect_right(target, "GRANT")
    ready_seconds = time.perf_counter() - started
    runtime = cluster.as_runtime(target)
    asyncio.run(check_stale_work(runtime, data))
    asyncio.run(check_reads(runtime, cluster.as_owner(target), settings, peppers, data))
    for statement in (
        "DELETE FROM public.ingest_keys",
        "UPDATE public.spans SET name = name",
        "DELETE FROM public.trace_deletions",
        "UPDATE public.projects SET replay_enabled = true",
        "UPDATE public.projects SET judge_model = 'fixture-judge'",
        "UPDATE public.eval_judgements SET verdict = 'fail'",
        "CREATE TABLE public.synthetic_probe (id int)",
    ):
        asyncio.run(refused(runtime, statement))
    assert asyncio.run(
        fetch(
            target,
            "SELECT count(*) FROM pg_proc p, aclexplode(coalesce(p.proacl, "
            "acldefault('f', p.proowner))) a WHERE p.pronamespace = "
            "'public'::regnamespace AND p.prosecdef AND a.grantee = 0",
        )
    ) == [(0,)]

    # Negative control: the same copy without the quarantine sends again.
    control = cluster.create()
    restore(control, archive, cluster.owner)
    cluster.migrate(control, monkeypatch, alembic_config)
    for operation in ("replay", "judge"):
        # The leased and the queued job of each would be sent.
        assert asyncio.run(work_queue(control, data["home"], operation)) == 2
        assert asyncio.run(work_queue(target, data["home"], operation)) == 0

    with capsys.disabled():
        print(
            f"\nrecovery: {manifest['spans'][0]} spans, database {size} bytes, "
            f"dump {archive.stat().st_size} bytes, pg_dump {dump_seconds:.2f}s, "
            f"pg_restore {restore_seconds:.2f}s, "
            f"restore to reconciled {ready_seconds:.2f}s"
        )


def test_failed_upgrade_keeps_the_previous_revision_and_the_copy_restores(
    cluster, monkeypatch, alembic_config, tmp_path
):
    pg_tool("pg_dump")
    database = cluster.create()
    cluster.migrate(database, monkeypatch, alembic_config, "0011_ingest_quota")
    asyncio.run(
        execute(
            cluster.as_owner(database),
            "INSERT INTO projects (id, name) VALUES "
            f"('{uuid4()}', 'Synthetic project')",
            # Makes 0012_retention fail after it created its tables.
            "CREATE FUNCTION public.request_trace_deletion(uuid, uuid, uuid) "
            "RETURNS text LANGUAGE sql AS 'SELECT NULL::text'",
        )
    )
    archive = tmp_path / "before-upgrade"
    before = contents(database)
    dump(database, archive)

    with pytest.raises(DBAPIError):
        cluster.migrate(database, monkeypatch, alembic_config)
    assert contents(database) == before

    # Fallback: the copy taken before the upgrade, in a new database.
    fallback = cluster.create()
    restore(fallback, archive, cluster.owner)
    assert contents(fallback) == before

    # Forward fix: remove the cause and run the upgrade again.
    asyncio.run(
        execute(
            cluster.as_owner(database),
            "DROP FUNCTION public.request_trace_deletion(uuid, uuid, uuid)",
        )
    )
    cluster.migrate(database, monkeypatch, alembic_config)
    assert contents(database)["projects"][0] == 1


def test_a_failure_after_0004_does_not_return_to_an_older_start(
    cluster, monkeypatch, alembic_config
):
    database = cluster.create()
    cluster.migrate(database, monkeypatch, alembic_config, "0003_sessions")
    asyncio.run(
        execute(
            cluster.as_owner(database),
            "CREATE TABLE public.retention_events (id int)",
        )
    )
    with pytest.raises(DBAPIError):
        cluster.migrate(database, monkeypatch, alembic_config)
    # 0004 commits its column early, so part of it outlives the rollback.
    assert asyncio.run(fetch(database, "SELECT version_num FROM alembic_version")) == [
        ("0003_sessions",)
    ]
    assert asyncio.run(
        fetch(
            database,
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_name = 'spans' AND column_name = 'ingest_fingerprint'",
        )
    ) == [(1,)]
    asyncio.run(
        execute(cluster.as_owner(database), "DROP TABLE public.retention_events")
    )
    cluster.migrate(database, monkeypatch, alembic_config)
