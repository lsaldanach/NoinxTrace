"""Trust boundaries of the integrated API: two projects and every kind of caller.

The case table below is the permission matrix of docs/THREAT-MODEL.md applied to
every mounted route. See docs/SECURITY-REVIEW.md for what other suites prove.
"""

import argparse
import asyncio
import logging
import os
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import sqlalchemy as sa
from fastapi.routing import iter_route_contexts
from httpx2 import ASGITransport, AsyncClient

from app import provider_gateway
from app.api.v1 import playground
from app.core.ingest_keys import IngestKeyService
from app.core.sessions import csrf_token, session_digest
from app.db.models import (
    BrowserSession,
    Dataset,
    DatasetRevision,
    EvalJudgement,
    EvalResult,
    EvalRun,
    IngestKey,
    Job,
    Membership,
    Price,
    Principal,
    Project,
    ProjectJobBudget,
    ReplayResult,
    Span,
    SpanSearchText,
    Trace,
    TraceDeletion,
)
from app.evaluation.cli import run_regress
from app.ingest.storage import commit_batch
from app.ingest.validation import Batch
from app.provider_gateway import Completion, Route, load_gateway
from app.read.cursors import utc_text
from tests.db.test_eval_runs_db import (
    ORIGIN,
    TOKENS,
    body,
    capture_case,
    dashboard,
    drain,
    make_revision,
    set_role,
    submit,
    synthetic,
)
from tests.db.test_replay_db import put_source
from tests.db.test_retention_db import run_sweep

SERVER = Path(__file__).resolve().parents[2]
EXTRA_TOKENS = {"viewer": "D" * 43, "outsider": "E" * 43}
# "operator" and "admin" belong to the home project only, "outsider" is an admin
# of the other project only.
SESSIONS = {
    "outsider": EXTRA_TOKENS["outsider"],
    "viewer": EXTRA_TOKENS["viewer"],
    "operator": TOKENS["second"],
    "admin": TOKENS["admin"],
}
CALLERS = ("anonymous", "ingest", *SESSIONS)
MODELS = {"replay": "fixture-model", "judge": "fixture-judge"}
VERDICT = '{"verdict": "pass", "score": 5, "uncertainty": "low"}'
ID_KEYS = (
    "project",
    "trace_id",
    "span_id",
    "dataset_id",
    "revision_id",
    "run_id",
    "queued_id",
    "replay_id",
)


class FakeProvider:
    """A local double for both paid routes. It never opens a connection."""

    def __init__(self):
        self.calls = 0
        self.failure = None

    def route(self, provider, model):
        if provider == "openai" and model in MODELS.values():
            return Route(provider, model, "https://example.invalid/model")
        return None

    def contains_credential(self, text):
        return "private-provider-fixture" in text

    async def complete(
        self, route, prompt, max_output_tokens, *, deadline, instructions=None
    ):
        self.calls += 1
        if self.failure:
            raise RuntimeError(self.failure)
        text = VERDICT if instructions else "synthetic answer"
        return Completion(text, 20, 4)


# --- The permission matrix ---------------------------------------------------


def edits(x):
    return {
        "trace_id": x["trace_id"],
        "span_id": x["span_id"],
        "provider": "openai",
        "model": MODELS["replay"],
        "prompt": "edited synthetic prompt",
    }


def span(name="Synthetic operation", **extra):
    return {
        "trace_id": str(uuid4()),
        "span_id": str(uuid4()),
        "parent_span_id": None,
        "started_at": utc_text(datetime.now(UTC)),
        "name": name,
        "kind": "model",
        "status": "success",
        "duration_ns": 1,
        "capture_policy_version": 1,
        **extra,
    }


def envelope(*spans):
    return {"schema_version": 1, "batch_id": str(uuid4()), "spans": list(spans)}


def otlp():
    now = str(int(datetime.now(UTC).timestamp() * 1_000_000_000))
    item = {
        "traceId": uuid4().hex,
        "spanId": uuid4().hex[:16],
        "name": "Synthetic operation",
        "startTimeUnixNano": now,
        "endTimeUnixNano": now,
    }
    return {"resourceSpans": [{"scopeSpans": [{"spans": [item]}]}]}


def query(x, **extra):
    return {"params": {"project_id": x["project"], **extra}}


def keyed(x, **extra):
    return query(x) | {"headers": {"Idempotency-Key": uuid4().hex}} | extra


versions = count(2)


def revision(x, *cases):
    return query(x) | {
        "json": {"version": next(versions), "cases": list(cases) or [synthetic("x")]}
    }


def run_request(x, **extra):
    return keyed(
        x, json=body(x["dataset_id"], x["revision_id"], {1: "a", 2: "b"}, **extra)
    )


def judgement(x):
    return keyed(
        x, json={"position": 1, "rubric_version": 1, "candidate": x["candidate"]}
    )


def none(_):
    return {}


INGEST = "ingest"  # only the ingest key
PUBLIC = "public"  # every caller gets the same answer
# Otherwise: the status for outsider, viewer, operator and admin, in that order.
# Anonymous callers and ingest keys get 401.
MEMBERS = (404, 200, 200, 200)  # any member reads summaries
CONTENT = (404, 404, 200, 200)  # operator or admin
KEYS = (403, 403, 403, 200)  # admin only
KEY_PATH = "/v1/projects/{project_id}/ingest-keys"

# (method, path template, expected, request builder). Order matters: the key is
# rotated before it is revoked, the trace is deleted near the end, logout is last.
CASES = [
    ("GET", "/healthz", PUBLIC, none),
    ("HEAD", "/healthz", PUBLIC, none),
    ("GET", "/readyz", PUBLIC, none),
    ("HEAD", "/readyz", PUBLIC, none),
    (
        "POST",
        "/v1/session",
        PUBLIC,
        lambda x: {
            "json": {"username": f"nobody-{uuid4().hex}", "password": "synthetic-wrong"}
        },
    ),
    ("GET", "/v1/session", (200, 200, 200, 200), none),
    ("POST", "/v1/ingest", INGEST, lambda x: {"json": envelope(span())}),
    ("POST", "/otlp/v1/traces", INGEST, lambda x: {"json": otlp()}),
    ("GET", "/v1/projects/{project_id}", (403, 200, 200, 200), none),
    ("GET", KEY_PATH, KEYS, none),
    ("POST", KEY_PATH, (403, 403, 403, 201), none),
    ("POST", KEY_PATH + "/{public_id}/rotate", (403, 403, 403, 201), none),
    ("POST", KEY_PATH + "/{public_id}/revoke", KEYS, none),
    ("GET", "/v1/traces", MEMBERS, query),
    ("GET", "/v1/traces/{trace_id}", MEMBERS, query),
    (
        "POST",
        "/v1/traces/search",
        CONTENT,
        lambda x: query(x) | {"json": {"terms": ["synthetic"]}},
    ),
    ("GET", "/v1/metrics", MEMBERS, query),
    ("GET", "/v1/datasets", MEMBERS, query),
    (
        "POST",
        "/v1/datasets",
        (404, 404, 201, 201),
        lambda x: query(x) | {"json": {"name": "Synthetic cases"}},
    ),
    (
        "POST",
        "/v1/datasets/{dataset_id}/revisions",
        (404, 404, 201, 201),
        revision,
    ),
    ("GET", "/v1/datasets/{dataset_id}/revisions", MEMBERS, query),
    (
        "GET",
        "/v1/datasets/{dataset_id}/revisions/{revision_id}",
        MEMBERS,
        query,
    ),
    ("POST", "/v1/eval-runs", (404, 404, 202, 202), run_request),
    ("GET", "/v1/eval-runs", MEMBERS, query),
    ("GET", "/v1/eval-runs/{run_id}", MEMBERS, query),
    # The operator cancels their own queued run, so the admin then conflicts.
    ("POST", "/v1/eval-runs/{queued_id}/cancel", (404, 404, 200, 409), query),
    ("GET", "/v1/eval-runs/{run_id}/judgements", MEMBERS, query),
    ("POST", "/v1/eval-runs/{run_id}/judgements", (404, 404, 202, 202), judgement),
    (
        "POST",
        "/v1/replay/preview",
        CONTENT,
        lambda x: query(x) | {"json": edits(x)},
    ),
    # The preview token is bound to the operator who confirmed it first.
    (
        "POST",
        "/v1/replay",
        (404, 404, 202, 409),
        lambda x: (
            query(x)
            | {
                "json": edits(x) | {"preview_token": x["token"]},
                "headers": {"Idempotency-Key": x["key"]},
            }
        ),
    ),
    # Replay results are visible only to the requester.
    ("GET", "/v1/replay/{replay_id}", (404, 404, 200, 404), query),
    (
        "DELETE",
        "/v1/projects/{project_id}/traces/{trace_id}",
        (403, 403, 403, 202),
        none,
    ),
    ("DELETE", "/v1/session", (204, 204, 204, 204), none),
]


def url(template, x):
    # The route template says {run_id}; the queued run is another fixture.
    return template.format(project_id=x["project"], **x)


def template_of(path):
    return path.replace("{queued_id}", "{run_id}")


# --- Fixtures ----------------------------------------------------------------


async def seed(env, project, who):
    """Give a project one of each resource, through the API where it exists.

    `who` is a principal of the eval-run helpers that may write to the project.
    """
    cookie = env.app.state.context.settings.session_cookie_name
    keys = IngestKeyService(env.app.state.context.peppers)
    async with env.owner.begin() as db:
        issued = await keys.create(db, project)
    source = await put_source(env.owner, project)
    dataset, revision_id = await make_revision(
        env, project, synthetic("a"), await capture_case(env, project)
    )
    payload = body(dataset, revision_id, {1: "a", 2: "captured answer"})
    async with client(env, cookie, TOKENS[who]) as writer:

        async def queue(prefix):
            key = f"{prefix}-{project}"[:40]
            queued = await submit(env, project, payload, key, client=writer, who=who)
            assert queued.status_code == 202, queued.text
            return queued.json()["eval_run_id"]

        run_id = await queue("done")
        await drain(env, project)
        queued_id = await queue("wait")

    x = {
        "project": str(project),
        "public_id": issued.info.public_id,
        "trace_id": source["trace_id"],
        "span_id": source["span_id"],
        "dataset_id": dataset,
        "revision_id": revision_id,
        "run_id": run_id,
        "queued_id": queued_id,
        "candidate": payload["candidate"],
    }
    async with client(env, cookie, TOKENS[who]) as replayer:
        preview = await replayer.post("/v1/replay/preview", **query(x), json=edits(x))
        assert preview.status_code == 200, preview.text
        x["token"] = preview.json()["preview_token"]
        x["key"] = preview.json()["idempotency_key"]
        confirmed = await replayer.post(
            "/v1/replay",
            **query(x),
            json=edits(x) | {"preview_token": x["token"]},
            headers={"Idempotency-Key": x["key"]},
        )
        assert confirmed.status_code == 202, confirmed.text
        x["replay_id"] = confirmed.json()["replay_id"]
    # A second key for the ingest caller: the matrix rotates and revokes the first.
    async with env.owner.begin() as db:
        caller = await keys.create(db, project)
    x["ingest_key"], x["ingest_key_id"] = caller.key, caller.info.public_id
    return x


@asynccontextmanager
async def client(env, cookie, token=None, *, bearer=None, **headers):
    """A caller. A dashboard caller sends an allowed Origin and its CSRF token."""
    headers = {"Origin": ORIGIN} | headers
    if token is not None:
        headers = {"X-CSRF-Token": csrf_token(token)} | headers
    if bearer is not None:
        headers["Authorization"] = f"Bearer {bearer}"
    async with AsyncClient(
        transport=ASGITransport(app=env.app), base_url=ORIGIN, headers=headers
    ) as http:
        if token is not None:
            http.cookies.set(cookie, token)
        yield http


@asynccontextmanager
async def world(database, settings, peppers):
    """Two seeded projects, every role and the local provider double."""
    async with dashboard(database, settings, peppers) as env:
        env.settings = settings
        env.provider = env.app.state.replay_gateway = FakeProvider()
        home, other = env.projects["home"], env.projects["other"]
        now = datetime.now(UTC)
        async with env.owner.begin() as db:
            await db.execute(
                sa.update(Project).values(
                    replay_enabled=True, judge_model=MODELS["judge"]
                )
            )
            await db.execute(sa.update(ProjectJobBudget).values(limit_units=1000))
            db.add_all(
                Price(
                    id=uuid4(),
                    provider="openai",
                    model=model,
                    version="fixture-v1",
                    currency="USD",
                    input_per_million=20,
                    output_per_million=25,
                    effective_from=now - timedelta(days=1),
                )
                for model in MODELS.values()
            )
            for name, project, role in (
                ("viewer", home, "viewer"),
                ("outsider", other, "admin"),
            ):
                env.ids[name] = uuid4()
                db.add(
                    Principal(
                        id=env.ids[name],
                        username=f"fixture-{name}",
                        password_hash="$argon2id$fixture",
                        created_at=now,
                    )
                )
                await db.flush()
                db.add(
                    Membership(
                        principal_id=env.ids[name],
                        project_id=project,
                        role=role,
                        created_at=now,
                    )
                )
                db.add(
                    BrowserSession(
                        token_digest=session_digest(EXTRA_TOKENS[name]),
                        principal_id=env.ids[name],
                        created_at=now,
                        last_seen_at=now,
                        expires_at=now + timedelta(days=1),
                    )
                )
        # "second" operates home alone; "actor" operates both projects.
        env.home = await seed(env, home, "second")
        env.other = await seed(env, other, "actor")
        yield env


@asynccontextmanager
async def callers(env):
    cookie = env.settings.session_cookie_name
    async with (
        client(env, cookie) as anonymous,
        client(env, cookie, bearer=env.home["ingest_key"]) as ingest,
        client(env, cookie, SESSIONS["outsider"]) as outsider,
        client(env, cookie, SESSIONS["viewer"]) as viewer,
        client(env, cookie, SESSIONS["operator"]) as operator,
        client(env, cookie, SESSIONS["admin"]) as admin,
    ):
        yield dict(
            zip(
                CALLERS,
                (anonymous, ingest, outsider, viewer, operator, admin),
                strict=True,
            )
        )


def app_routes(app):
    return {
        (method, route.path)
        for route in iter_route_contexts(app.routes)
        for method in route.methods
    }


def expected_status(method, path, expected, caller):
    if expected == INGEST:
        return 200 if caller == "ingest" else 401
    if expected == PUBLIC:
        return 401 if path == "/v1/session" else 200
    if caller in ("anonymous", "ingest"):
        return 401
    return expected[CALLERS.index(caller) - 2]


# --- Tests -------------------------------------------------------------------


def test_every_route_enforces_the_permission_matrix(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        settings = auth_settings(otlp_enabled=True)
        async with world(migrated_database, settings, peppers) as env:
            # A new route fails here until somebody classifies it.
            listed = [(method, template_of(path)) for method, path, _, _ in CASES]
            assert len(listed) == len(set(listed))
            assert set(listed) == app_routes(env.app)

            wrong = []
            async with callers(env) as who:
                for method, path, expected, build in CASES:
                    for name in CALLERS:
                        response = await who[name].request(
                            method, url(path, env.home), **build(env.home)
                        )
                        status = expected_status(method, path, expected, name)
                        if response.status_code != status:
                            wrong.append(
                                (method, path, name, response.status_code, status)
                            )
                assert wrong == []
                # Logout was the last case: the revoked cookies open nothing.
                for method, path, expected, build in CASES:
                    if expected in (PUBLIC, INGEST):
                        continue
                    for name, token in SESSIONS.items():
                        who[name].cookies.set(settings.session_cookie_name, token)
                        response = await who[name].request(
                            method, url(path, env.home), **build(env.home)
                        )
                        assert response.status_code == 401, (method, path, name)

    asyncio.run(exercise())


def test_state_changes_need_csrf_origin_bounded_bodies_and_a_live_key(
    migrated_database, auth_settings, peppers
):
    # Every body bound in the application is at most 1 MiB.
    oversized = b" " * (1024 * 1024 + 1)
    # These routes read no body.
    bodiless = {KEY_PATH + "/{public_id}/revoke", "/v1/eval-runs/{queued_id}/cancel"}

    async def exercise():
        settings = auth_settings(otlp_enabled=True)
        async with (
            world(migrated_database, settings, peppers) as env,
            callers(env) as who,
        ):
            for method, path, expected, build in CASES:
                if method in ("GET", "HEAD") or path == "/v1/session":
                    continue
                target = url(path, env.home)
                request = build(env.home)
                if expected != INGEST:
                    for name in ("operator", "admin"):
                        token = who[name].headers["x-csrf-token"]
                        for broken in (
                            {"X-CSRF-Token": "0" * len(token)},
                            {"Origin": "https://attacker.test"},
                            {"Origin": "null"},
                        ):
                            refused = await who[name].request(
                                method,
                                target,
                                **request
                                | {"headers": request.get("headers", {}) | broken},
                            )
                            assert refused.status_code == 403, (path, broken)
                if method == "POST" and path not in bodiless:
                    sender = who["ingest" if expected == INGEST else "admin"]
                    request.pop("json", None)
                    request["headers"] = request.get("headers", {}) | {
                        "Content-Type": "application/json"
                    }
                    refused = await sender.post(target, content=oversized, **request)
                    assert refused.status_code == 413, (path, refused.status_code)
            # A refused logout leaves the session open.
            for name in SESSIONS:
                token = who[name].headers["x-csrf-token"]
                for broken in (
                    {"X-CSRF-Token": "0" * len(token)},
                    {"Origin": "https://attacker.test"},
                ):
                    refused = await who[name].delete("/v1/session", headers=broken)
                    assert refused.status_code == 403, (name, broken)
                still = await who[name].get("/v1/session")
                assert still.status_code == 200, name
            cross_origin = await who["anonymous"].post(
                "/v1/session",
                headers={"Origin": "https://attacker.test"},
                json={"username": "nobody", "password": "synthetic-wrong"},
            )
            assert cross_origin.status_code == 403
            large = await who["anonymous"].post(
                "/v1/session",
                headers={"Content-Type": "application/json"},
                content=oversized,
            )
            assert large.status_code == 413

            # A revoked key stops both ingest routes on the next request.
            public_id = env.home["ingest_key_id"]
            revoked = await who["admin"].post(
                f"/v1/projects/{env.home['project']}/ingest-keys/{public_id}/revoke"
            )
            assert revoked.status_code == 200, revoked.text
            for path, payload in (
                ("/v1/ingest", envelope(span())),
                ("/otlp/v1/traces", otlp()),
            ):
                refused = await who["ingest"].post(path, json=payload)
                assert refused.status_code == 401, path

    asyncio.run(exercise())


async def footprint(env, project):
    """Everything project B holds that a caller could create, change or charge."""
    tables = (
        Trace,
        Span,
        SpanSearchText,
        Dataset,
        DatasetRevision,
        EvalRun,
        EvalResult,
        EvalJudgement,
        ReplayResult,
        IngestKey,
        TraceDeletion,
    )
    async with env.owner() as db:
        counts = [
            await db.scalar(
                sa.select(sa.func.count())
                .select_from(table)
                .where(table.project_id == project)
            )
            for table in tables
        ]
        jobs = await db.execute(
            sa.select(Job.id, Job.state, Job.actual_units)
            .where(Job.project_id == project)
            .order_by(Job.id)
        )
        budget = await db.get(ProjectJobBudget, project)
        keys = await db.execute(
            sa.select(IngestKey.public_id, IngestKey.revoked_at, IngestKey.rotated_at)
            .where(IngestKey.project_id == project)
            .order_by(IngestKey.public_id)
        )
        return counts, jobs.all(), (budget.held_units, budget.spent_units), keys.all()


def missing_from(x):
    """The same request with identifiers that exist nowhere."""
    return (
        x
        | {key: str(uuid4()) for key in ID_KEYS}
        | {"public_id": "0" * len(x["public_id"])}
    )


def signed_confirmation(env, caller, x):
    """A replay confirmation whose signature is valid for this caller and project.

    A preview cannot be issued for another project's span, so the test signs one.
    The answer then comes from the project filter and not from the signature.
    """
    principal = env.ids[{"operator": "second", "admin": "admin"}[caller]]
    access = SimpleNamespace(
        auth=SimpleNamespace(principal=SimpleNamespace(principal_id=principal)),
        project_id=UUID(x["project"]),
    )
    key = uuid4().hex
    expiry = int(datetime.now(UTC).timestamp()) + playground.PREVIEW_SECONDS
    grant = f"{key}.{expiry}.1.{'0' * 64}"
    signature = playground._signature(
        env.app.state.context.peppers,
        access,
        playground.ReplayEdits(**edits(x)),
        grant,
    )
    return query(x) | {
        "json": edits(x) | {"preview_token": f"{grant}.{signature}"},
        "headers": {"Idempotency-Key": key},
    }


def foreign_status(method, path, caller, own_project):
    """The one status for another project's identifiers, per route and caller."""
    if not own_project:
        # Path-project routes answer 403 and query-project routes 404.
        return 403 if path.startswith("/v1/projects/") else 404
    if path.startswith(KEY_PATH):
        return 403
    if method == "DELETE":
        return 403 if caller == "operator" else 404
    return 404


def comparable(response):
    payload = response.json()
    payload.pop("request_id", None)
    return response.status_code, payload


def test_another_project_looks_like_one_that_does_not_exist(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        settings = auth_settings(otlp_enabled=True)
        async with world(migrated_database, settings, peppers) as env:
            b = env.other
            before = await footprint(env, env.projects["other"])
            calls = env.provider.calls
            async with callers(env) as who:

                async def both(name, method, path, build, first, second, status):
                    one = await who[name].request(
                        method, url(path, first), **build(first)
                    )
                    two = await who[name].request(
                        method, url(path, second), **build(second)
                    )
                    assert comparable(one) == comparable(two), (name, method, path)
                    assert one.status_code == status, (name, method, path, one.text)
                    return one

                for method, path, expected, build in CASES:
                    if expected in (PUBLIC, INGEST) or path == "/v1/session":
                        continue
                    for name in ("operator", "admin"):
                        # B's project and resources against a project nobody has.
                        await both(
                            name,
                            method,
                            path,
                            build,
                            b,
                            missing_from(b),
                            foreign_status(method, path, name, False),
                        )
                        # A's own project with B's resource identifiers. Some
                        # routes take none and act on A, which is the matrix's job.
                        ids_in_body = (
                            "/v1/eval-runs",
                            "/v1/replay/preview",
                            "/v1/replay",
                        )
                        path_ids = "{" in path.replace("{project_id}", "")
                        if not path_ids and (
                            method != "POST" or path not in ids_in_body
                        ):
                            continue
                        own = build
                        if (method, path) == ("POST", "/v1/replay"):
                            own = partial(signed_confirmation, env, name)
                        a = {"project": env.home["project"]}
                        await both(
                            name,
                            method,
                            path,
                            own,
                            b | a,
                            missing_from(b) | a,
                            foreign_status(method, path, name, True),
                        )

                # Identifiers that travel only in a body.
                mixed = b | {"project": env.home["project"]}
                mixed["dataset_id"] = env.home["dataset_id"]
                nowhere = missing_from(b) | {
                    "project": mixed["project"],
                    "dataset_id": env.home["dataset_id"],
                }

                def capture(x):
                    return revision(
                        x,
                        {
                            "provenance": "capture",
                            "source_trace_id": x["trace_id"],
                            "source_span_id": x["span_id"],
                        },
                    )

                await both(
                    "admin",
                    "POST",
                    "/v1/datasets/{dataset_id}/revisions",
                    capture,
                    mixed,
                    nowhere,
                    404,
                )

                # B's passing run cannot serve as A's baseline.
                def baseline(x):
                    return run_request(env.home, baseline_run_id=x["run_id"])

                await both(
                    "operator", "POST", "/v1/eval-runs", baseline, b, nowhere, 409
                )

                # Listings, totals and search return A's data and nothing of B's.
                secret = f"crossproject{uuid4().hex}"
                mine = f"ownproject{uuid4().hex}"
                for project, value in (("other", secret), ("home", mine)):
                    await commit_batch(
                        env.owner,
                        env.projects[project],
                        Batch(
                            str(uuid4()),
                            [span(input={"state": "captured", "value": value})],
                        ),
                    )
                async with env.owner() as db:
                    traces = await db.scalar(
                        sa.select(sa.func.count())
                        .select_from(Trace)
                        .where(Trace.project_id == env.projects["home"])
                    )
                for name in ("operator", "admin"):
                    for term, hits in ((secret, 0), (mine, 1)):
                        found = await who[name].post(
                            "/v1/traces/search",
                            **query(env.home),
                            json={"terms": [term]},
                        )
                        assert found.status_code == 200, found.text
                        assert len(found.json()["hits"]) == hits
                    listed = await who[name].get("/v1/traces", **query(env.home))
                    assert listed.status_code == 200, listed.text
                    assert env.home["trace_id"] in listed.text
                    assert b["trace_id"] not in listed.text
                    totals = await who[name].get("/v1/metrics", **query(env.home))
                    assert totals.status_code == 200, totals.text
                    assert totals.json()["trace_count"] == traces
                    for x, status in ((env.home, 200), (b, 404)):
                        one = await who[name].get(
                            "/v1/metrics",
                            **query(env.home, trace_id=x["trace_id"]),
                        )
                        assert one.status_code == status, one.text
                keys = await who["admin"].get(
                    f"/v1/projects/{env.home['project']}/ingest-keys"
                )
                assert keys.status_code == 200, keys.text
                assert env.home["public_id"] in keys.text
                assert b["public_id"] not in keys.text
                control = await who["outsider"].post(
                    "/v1/traces/search", **query(b), json={"terms": [secret]}
                )
                assert len(control.json()["hits"]) == 1
            assert env.provider.calls == calls
            after = await footprint(env, env.projects["other"])
            # Only the span ingested above is new in B.
            assert after[1:] == before[1:]
            assert [y - x for x, y in zip(before[0], after[0], strict=True)] == [
                1,
                1,
                1,
                *[0] * 8,
            ]

    asyncio.run(exercise())


def test_deleting_a_colliding_trace_leaves_the_other_project_intact(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home, other = env.projects["home"], env.projects["other"]
            shared = span(input={"state": "captured", "value": "synthetic text"})
            for project in (home, other):
                await commit_batch(env.owner, project, Batch(str(uuid4()), [shared]))
            cookie = env.app.state.context.settings.session_cookie_name
            async with client(env, cookie, TOKENS["admin"]) as admin:
                refused = await admin.delete(
                    f"/v1/projects/{other}/traces/{shared['trace_id']}"
                )
                assert refused.status_code == 403
                accepted = await admin.delete(
                    f"/v1/projects/{home}/traces/{shared['trace_id']}"
                )
                assert accepted.status_code == 202, accepted.text
            for project in (home, other):
                await run_sweep(env.owner, project, "deletions", limit=100)
            async with env.owner() as db:
                for table in (Span, SpanSearchText):
                    left = await db.scalars(sa.select(table.project_id))
                    assert left.all() == [other], table.__name__

    asyncio.run(exercise())


def test_the_separate_runner_and_the_cli_stay_inside_a_project(
    migrated_database, auth_settings, peppers, tmp_path, monkeypatch
):
    marker = f"synthmark-{uuid4().hex}"

    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as env:
            home, other = env.projects["home"], env.projects["other"]
            runs = {}
            for project in (home, other):
                dataset, revision_id = await make_revision(
                    env, project, synthetic(marker)
                )
                queued = await submit(
                    env,
                    project,
                    body(dataset, revision_id, {1: marker}),
                    f"runner-{project}"[:40],
                )
                assert queued.status_code == 202, queued.text
                runs[project] = queued.json()["eval_run_id"]

            # A least-privilege login, as the deployed runner has.
            login, password = f"runner_login_{uuid4().hex}", uuid4().hex
            async with env.owner.begin() as db:
                connection = await db.connection()
                await connection.exec_driver_sql(
                    f"CREATE ROLE {login} LOGIN PASSWORD '{password}' IN ROLE {env.role}"
                )
            database = env.url.set(username=login, password=password)
            database = database.render_as_string(hide_password=False)

            async def states():
                async with env.owner() as db:
                    rows = await db.execute(sa.select(Job.project_id, Job.state))
                    return dict(rows.all())

            # The CLI cannot reach a run through another project.
            monkeypatch.setenv("NOINXTRACE_DATABASE_URL", database)
            code = await asyncio.to_thread(
                run_regress,
                argparse.Namespace(project_id=str(home), run_id=runs[other]),
            )
            assert code == 1
            assert await states() == {home: "queued", other: "queued"}

            # The actor loses the right to run evaluations in B only.
            await set_role(env, "actor", other, "viewer")
            log = tmp_path / "runner.log"
            environment = {
                key: value
                for key, value in os.environ.items()
                if not key.startswith("NOINXTRACE_")
            }
            environment["NOINXTRACE_DATABASE_URL"] = database
            with log.open("w") as output:
                runner = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-B",
                    "-m",
                    "app.evaluation.worker",
                    cwd=SERVER,
                    env=environment,
                    stdout=output,
                    stderr=asyncio.subprocess.STDOUT,
                )
            try:
                wanted = {home: "succeeded", other: "cancelled"}
                for _ in range(300):
                    if await states() == wanted or runner.returncode is not None:
                        break
                    await asyncio.sleep(0.1)
                assert await states() == wanted, log.read_text()
            finally:
                # Only the process this test started.
                if runner.returncode is None:
                    runner.kill()
                await asyncio.wait_for(runner.wait(), timeout=20)
                async with env.owner.begin() as db:
                    connection = await db.connection()
                    await connection.exec_driver_sql(f"DROP ROLE {login}")
            assert marker not in log.read_text()
            async with env.owner() as db:
                scored = await db.scalars(sa.select(EvalResult.project_id))
                assert set(scored) == {home}
                spent = await db.scalars(sa.select(ProjectJobBudget.spent_units))
                assert set(spent) == {0}

    asyncio.run(exercise())


def test_synthetic_markers_stay_out_of_logs_errors_and_metrics(
    migrated_database, auth_settings, peppers, monkeypatch, caplog
):
    marker = f"synthmark{uuid4().hex}"
    caplog.set_level(logging.INFO)

    async def exercise():
        async with world(migrated_database, auth_settings(), peppers) as env:
            errors = []
            x = env.home
            captured = {"state": "captured", "value": marker}
            async with callers(env) as who:

                async def call(name, method, path, **request):
                    response = await who[name].request(method, path, **request)
                    if response.status_code >= 400:
                        errors.append(response)
                    return response

                # Accepted content that carries the marker.
                sent = await call(
                    "ingest",
                    "POST",
                    "/v1/ingest",
                    json=envelope(span(marker, input=captured, output=captured)),
                )
                assert sent.status_code == 200, sent.text
                await call(
                    "operator",
                    "POST",
                    "/v1/traces/search",
                    **query(x),
                    json={"terms": [marker]},
                )
                await call(
                    "operator",
                    "POST",
                    "/v1/datasets",
                    **query(x),
                    json={"name": marker},
                )
                await call(
                    "operator",
                    "POST",
                    "/v1/replay/preview",
                    **query(x),
                    json=edits(x) | {"prompt": marker},
                )
                # Refused and malformed requests that carry it.
                for name in CALLERS:
                    await call(
                        name,
                        "POST",
                        "/v1/session",
                        json={"username": marker, "password": marker},
                    )
                    await call(
                        name,
                        "POST",
                        "/v1/datasets",
                        **query(x),
                        json={"name": marker, marker: marker},
                    )
                    await call(
                        name,
                        "POST",
                        "/v1/ingest",
                        headers={"Authorization": f"Bearer {marker}"},
                        content=marker,
                    )
                    await call(name, "GET", f"/v1/traces/{marker}", **query(x))
                    await call(name, "GET", "/v1/traces", params={"project_id": marker})

                # A provider failure and an unexpected fault that quote it.
                env.provider.failure = marker
                calls = env.provider.calls
                judged = await call(
                    "operator",
                    "POST",
                    f"/v1/eval-runs/{x['run_id']}/judgements",
                    **judgement(x),
                )
                assert env.provider.calls == calls + 1, judged.text
                assert judged.status_code == 503, judged.text

                async def broken(*args, **kwargs):
                    raise RuntimeError(marker)

                monkeypatch.setattr("app.api.v1.traces.repository.trace_detail", broken)
                crashed = await call(
                    "operator", "GET", f"/v1/traces/{x['trace_id']}", **query(x)
                )
                assert crashed.status_code == 500

            assert len(errors) > 20
            # The test client logs its own request lines; only the server counts.
            records = [r for r in caplog.records if not r.name.startswith("httpx")]
            # The unexpected fault was captured, so an absent marker means something.
            assert any(
                r.name == "noinxtrace.http" and "type=RuntimeError" in r.getMessage()
                for r in records
            )
            logged = "\n".join(caplog.handler.format(record) for record in records)
            metrics = env.app.state.metrics.exposition().decode("ascii")
            secrets = [marker, x["ingest_key"], *SESSIONS.values()]
            secrets += [csrf_token(token) for token in SESSIONS.values()]
            for value in secrets:
                assert value not in logged
                assert value not in metrics
                assert all(value not in response.text for response in errors)
            for identifier in (x["project"], x["trace_id"], x["public_id"]):
                assert identifier not in metrics

    asyncio.run(exercise())


def test_no_provider_traffic_without_configuration_and_project_approval(
    migrated_database, auth_settings, peppers, monkeypatch
):
    attempts = []

    async def refuse_connect():
        attempts.append("provider")
        raise OSError("synthetic network refusal")

    monkeypatch.setattr(provider_gateway, "_connect", refuse_connect)
    for name in (
        "NOINXTRACE_REPLAY_OPENAI_MODELS",
        "NOINXTRACE_REPLAY_OPENAI_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)

    async def exercise():
        async with world(migrated_database, auth_settings(), peppers) as env:
            # Any name resolution outside the test database is an attempt too.
            loop = asyncio.get_running_loop()
            resolve = loop.getaddrinfo

            async def guarded(host, *args, **kwargs):
                if host != env.url.host:
                    attempts.append(host)
                    raise OSError("synthetic network refusal")
                return await resolve(host, *args, **kwargs)

            monkeypatch.setattr(loop, "getaddrinfo", guarded)
            x = env.home
            judgements = f"/v1/eval-runs/{x['run_id']}/judgements"

            unconfigured = load_gateway()
            monkeypatch.setenv(
                "NOINXTRACE_REPLAY_OPENAI_MODELS", ",".join(MODELS.values())
            )
            monkeypatch.setenv(
                "NOINXTRACE_REPLAY_OPENAI_API_KEY", "synthetic-provider-key"
            )
            configured = load_gateway()

            async def allow(replay, judge_model):
                async with env.owner.begin() as db:
                    await db.execute(
                        sa.update(Project).values(
                            replay_enabled=replay, judge_model=judge_model
                        )
                    )

            async with callers(env) as who:

                async def preview():
                    return await who["operator"].post(
                        "/v1/replay/preview", **query(x), json=edits(x)
                    )

                async def judge():
                    return await who["operator"].post(judgements, **judgement(x))

                # A preview issued while everything is allowed. It only reads.
                env.app.state.replay_gateway = configured
                issued = await preview()
                assert issued.status_code == 200, issued.text
                grant = issued.json()

                async def confirm():
                    return await who["operator"].post(
                        "/v1/replay",
                        **query(x),
                        json=edits(x) | {"preview_token": grant["preview_token"]},
                        headers={"Idempotency-Key": grant["idempotency_key"]},
                    )

                async def paid():
                    return [
                        (await act()).status_code for act in (preview, judge, confirm)
                    ]

                # Projects allow both, but the deployment configures no provider.
                env.app.state.replay_gateway = unconfigured
                assert await paid() == [404, 404, 404]

                # A configured provider, but the project allows neither.
                env.app.state.replay_gateway = configured
                await allow(False, None)
                assert await paid() == [404, 404, 404]
                assert attempts == []

                # Control: with both switches the guarded connection is reached.
                await allow(True, MODELS["judge"])
                for act in (judge, confirm):
                    sent = await act()
                    assert sent.status_code == 202, sent.text
                    # Nothing was written, so neither call can have been charged.
                    assert sent.json()["state"] == "failed"
                    assert sent.json()["actual_minor_units"] == 0
                assert attempts == ["provider", "provider"]

    asyncio.run(exercise())
