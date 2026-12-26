"""Load deterministic synthetic traces for two projects into a local stack.

Run ``python -m app.seed`` from the host, or through the migration service in
Compose (see ``make seed``). The command refuses any API that is not on the
loopback and any database that is not local; the Compose service names ``api``
and ``db`` are accepted only inside the migration service, which sets
``COMPOSE_MARKER``. It needs an existing administrator, created with
``app.cli bootstrap``, who signs in first.

Once that sign-in succeeds and the account holds the admin role in a project,
it creates two fixed projects, grants that administrator access to both and
issues a short-lived ingest key for each. Spans reach the API through the public
``/v1/ingest`` route. Every identifier, time offset and count derives from a
fixed random seed and from one anchor time, which a second run re-reads from the
stored data, so repeating the command adds nothing new. The keys live only in
memory and are revoked at the end. Data are synthetic, and the command prints no
key, password or span content.
"""

import argparse
import asyncio
import getpass
import json
import os
import sys
import warnings
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection, HTTPException
from http.cookies import CookieError, SimpleCookie
from random import Random
from urllib.parse import urlsplit
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.authorization import Role
from app.db.models import Membership, Principal, Project, Trace
from app.db.session import (
    create_database_engine,
    create_session_factory,
    database_url,
)

UTC = timezone.utc  # noqa: UP017 - keeps the module importable on older tooling.

SEED = 20_260_101
TRACES_PER_PROJECT = 6
SPANS_PER_TRACE = 5
CAPTURE_POLICY_VERSION = 1
DEFAULT_API_URL = "http://127.0.0.1:8000"
DASHBOARD_ORIGIN = "http://127.0.0.1:3000"
# Loopback names are always accepted. The Compose service names are accepted
# only when the migration service in docker-compose.yml, which the user does not
# configure, sets this variable to this value.
COMPOSE_MARKER_VARIABLE = "NOINXTRACE_COMPOSE_MIGRATE"
COMPOSE_MARKER = "1"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
KEY_LIFETIME = timedelta(minutes=10)
SEED_AGE = timedelta(hours=3)
_MAX_RESPONSE = 65_536


@dataclass(frozen=True)
class SeedProject:
    id: UUID
    name: str
    agent: str
    retrieval: str
    model: str
    tool: str
    child_tool: str
    provider: str
    model_name: str
    scenarios: tuple[str, ...]


PROJECTS = (
    SeedProject(
        id=UUID("5eed0001-0000-4000-8000-000000000001"),
        name="Seed: support desk",
        agent="support.agent",
        retrieval="kb.search",
        model="chat.completion",
        tool="tool.fetch_order",
        child_tool="tool.http_get",
        provider="synthetic",
        model_name="synthetic-chat-1",
        scenarios=("ok", "error", "cancelled", "unknown_usage", "ok", "error"),
    ),
    SeedProject(
        id=UUID("5eed0002-0000-4000-8000-000000000002"),
        name="Seed: research lab",
        agent="research.agent",
        retrieval="papers.search",
        model="summary.completion",
        tool="tool.read_paper",
        child_tool="tool.parse_pdf",
        provider="synthetic",
        model_name="synthetic-reasoner-2",
        scenarios=("ok", "unknown_usage", "error", "cancelled", "ok", "ok"),
    ),
)


class SeedError(Exception):
    """A content-free failure suitable for the terminal."""


# ---------------------------------------------------------------- targets


def _inside_compose() -> bool:
    return os.environ.get(COMPOSE_MARKER_VARIABLE) == COMPOSE_MARKER


def _allowed_hosts(service: str) -> frozenset[str]:
    return LOOPBACK_HOSTS | {service} if _inside_compose() else LOOPBACK_HOSTS


def check_api_target(url: str) -> tuple[str, int]:
    """Return the host and port of a loopback or Compose-internal API, or raise."""
    try:
        parts = urlsplit(url)
        port = parts.port
        host = parts.hostname
    except ValueError:
        raise SeedError("The API address is invalid.") from None
    if (
        parts.scheme != "http"
        or host is None
        or host not in _allowed_hosts("api")
        or parts.username is not None
        or parts.password is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        raise SeedError(
            "Seeding is limited to http://127.0.0.1, http://[::1] or "
            "http://localhost (http://api inside Compose) without credentials, "
            "a path or a query."
        )
    return host, 8000 if port is None else port


def check_database_target() -> None:
    try:
        url = database_url()
    except RuntimeError as error:
        # These messages name the variable and never echo its value.
        raise SeedError(str(error)) from None
    # asyncpg applies the query string on top of the URL, so ``?host=...`` or a
    # service file could point elsewhere. A local stack needs no query at all.
    host = url.host
    if url.query or host is None or "," in host or host not in _allowed_hosts("db"):
        raise SeedError("Seeding needs a local database, not a remote one.")


# ------------------------------------------------------------ synthetic data


def _uuid(rng: Random) -> str:
    return str(UUID(int=rng.getrandbits(128), version=4))


def _stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def layout() -> tuple[list[str], list[list[str]]]:
    """Trace and span identifiers shared by both projects.

    A span ID is unique only within its project, so both projects reuse these.
    """
    rng = Random(SEED)  # noqa: S311
    traces = [_uuid(rng) for _ in range(TRACES_PER_PROJECT)]
    spans = [[_uuid(rng) for _ in range(SPANS_PER_TRACE)] for _ in traces]
    return traces, spans


def _capture(index: int) -> tuple[dict, dict]:
    question = {
        "state": "captured",
        "value": [
            {
                "role": "user",
                "content": f"Synthetic question {index + 1} about a fictional case.",
            }
        ],
    }
    answer = {
        "state": "captured",
        "value": [{"role": "assistant", "content": f"Synthetic answer {index + 1}."}],
    }
    # Rotate the three states: captured, masked (stored text withheld), omitted.
    return [
        (question, answer),
        ({"state": "masked"}, {"state": "masked"}),
        ({"state": "omitted"}, {"state": "omitted"}),
    ][index % 3]


def build_batches(project_index: int, anchor: datetime) -> list[dict[str, object]]:
    """Return one v1 batch per synthetic trace of a project. Pure and deterministic."""
    project = PROJECTS[project_index]
    trace_ids, span_ids = layout()
    rng = Random(SEED + 1 + project_index)  # noqa: S311
    batches = []
    for index, scenario in enumerate(project.scenarios):
        start = anchor + timedelta(minutes=10 * index)
        retrieval_ms = rng.randrange(20, 80)
        model_ms = rng.randrange(200, 900)
        tool_ms = rng.randrange(60, 300)
        input_tokens = rng.randrange(80, 900)
        output_tokens = rng.randrange(20, 400)
        root_id, retrieval_id, model_id, tool_id, child_id = span_ids[index]
        t_retrieval = 5
        t_model = t_retrieval + retrieval_ms
        t_tool = t_model + model_ms
        root_ms = t_tool + tool_ms + 5

        def span(
            span_id,
            parent,
            name,
            kind,
            offset_ms,
            duration_ms,
            status="success",
            trace=trace_ids[index],
            start=start,
        ):
            record = {
                "trace_id": trace,
                "span_id": span_id,
                "parent_span_id": parent,
                "name": name,
                "kind": kind,
                "status": status,
                "started_at": _stamp(start + timedelta(milliseconds=offset_ms)),
                "duration_ns": duration_ms * 1_000_000,
                "capture_policy_version": CAPTURE_POLICY_VERSION,
            }
            return record

        failed = scenario == "error"
        cancelled = scenario == "cancelled"
        root = span(
            root_id,
            None,
            project.agent,
            "agent",
            0,
            root_ms,
            "error" if failed else "success",
        )
        retrieval = span(
            retrieval_id,
            root_id,
            project.retrieval,
            "retrieval",
            t_retrieval,
            retrieval_ms,
        )
        retrieval["events"] = [
            {"name": "retrieval complete", "offset_ns": retrieval_ms * 900_000}
        ]
        model = span(model_id, root_id, project.model, "model", t_model, model_ms)
        model["provider"] = project.provider
        model["model"] = project.model_name
        if scenario != "unknown_usage":
            model["usage"] = {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
            }
        question, answer = _capture(index)
        model["input"], model["output"] = question, answer
        tool_status = "error" if failed else "cancelled" if cancelled else "success"
        tool = span(
            tool_id, root_id, project.tool, "tool", t_tool, tool_ms, tool_status
        )
        child = span(
            child_id,
            tool_id,
            project.child_tool,
            "tool",
            t_tool + 10,
            max(tool_ms - 20, 1),
            tool_status,
        )
        if failed:
            root["error"] = {"class": "ToolError"}
            tool["error"] = {"class": "ToolError"}
            child["error"] = {"class": "TimeoutError"}
        batches.append(
            {
                "schema_version": 1,
                "batch_id": _uuid(rng),
                "spans": [root, retrieval, model, tool, child],
            }
        )
    return batches


def anchor_from(now: datetime) -> datetime:
    """A whole second a few hours back keeps the data inside the default window."""
    return (now - SEED_AGE).astimezone(UTC).replace(microsecond=0)


# ---------------------------------------------------------------- database


async def _prepare(
    factory: async_sessionmaker[AsyncSession], principal_id: UUID, now: datetime
) -> datetime:
    """Create the projects and memberships if absent. Return the data anchor.

    Call this only after the principal signed in and holds the admin role.
    """
    first_trace = UUID(layout()[0][0])
    async with factory() as db, db.begin():
        # The session answer is not trusted alone: the database must agree.
        is_admin = await db.scalar(
            sa.select(Membership.principal_id)
            .join(Principal, Principal.id == Membership.principal_id)
            .where(
                Membership.principal_id == principal_id,
                Membership.role == Role.ADMIN.value,
                Principal.disabled_at.is_(None),
            )
            .limit(1)
        )
        if is_admin is None:
            raise SeedError("The account is not a project administrator.")
        for project in PROJECTS:
            await db.execute(
                insert(Project)
                .values(id=project.id, name=project.name, created_at=now)
                .on_conflict_do_nothing(index_elements=[Project.id])
            )
            await db.execute(
                insert(Membership)
                .values(
                    principal_id=principal_id,
                    project_id=project.id,
                    role=Role.ADMIN.value,
                    created_at=now,
                )
                .on_conflict_do_nothing(
                    index_elements=[Membership.principal_id, Membership.project_id]
                )
            )
        existing = await db.scalar(
            sa.select(Trace.started_at).where(
                Trace.project_id == PROJECTS[0].id, Trace.trace_id == first_trace
            )
        )
    # A repeated run reuses the stored anchor, so each span is identical.
    return existing.astimezone(UTC) if existing is not None else anchor_from(now)


# -------------------------------------------------------------------- HTTP


def _request(
    host: str,
    port: int,
    method: str,
    path: str,
    expected: int,
    *,
    headers: dict[str, str] | None = None,
    payload: object = None,
) -> tuple[bytes, str]:
    # Direct HTTP to the checked address, with no proxy and no redirect following.
    connection = HTTPConnection(host, port, timeout=5)
    try:
        request_headers = {"Origin": DASHBOARD_ORIGIN, **(headers or {})}
        body = None
        if payload is not None:
            body = json.dumps(payload, separators=(",", ":"))
            request_headers["Content-Type"] = "application/json"
        connection.request(method, path, body, request_headers)
        with connection.getresponse() as response:
            if response.status == 409 and path == "/v1/ingest":
                raise SeedError(
                    "Stored seed spans differ from this run (HTTP 409). This happens "
                    "after a seeded trace was deleted or expired. Seed an empty "
                    "database instead."
                )
            if response.status != expected:
                raise SeedError(
                    f"The API returned HTTP {response.status} for {method}."
                )
            if expected == 204:
                return b"", ""
            data = response.read(_MAX_RESPONSE + 1)
            if len(data) > _MAX_RESPONSE:
                raise SeedError("An API response exceeded the seed limit.")
            return data, response.headers.get("Set-Cookie", "")
    finally:
        connection.close()


# -------------------------------------------------------------------- seed


@dataclass(frozen=True)
class ProjectReport:
    name: str
    traces: int
    spans: int
    accepted: int
    duplicates: int


def seed(
    api_url: str,
    username: str,
    password: str,
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> list[ProjectReport]:
    host, port = check_api_target(api_url)
    check_database_target()
    moment = now()
    ready, _ = _request(host, port, "GET", "/readyz", 200)
    if ready != b"ready":
        raise SeedError("The API did not return the expected readiness response.")
    # Nothing is written anywhere until this sign-in succeeds.
    body, cookie_header = _request(
        host,
        port,
        "POST",
        "/v1/session",
        200,
        payload={"username": username, "password": password},
    )
    session = json.loads(body)
    cookie = next(iter(SimpleCookie(cookie_header).values()))
    headers = {
        "Cookie": cookie.OutputString(attrs=[]),
        "X-CSRF-Token": session["csrf_token"],
    }
    key_ids: dict[str, str] = {}
    try:
        if not any(
            item.get("role") == Role.ADMIN.value for item in session["memberships"]
        ):
            raise SeedError("The account is not a project administrator.")
        principal_id = UUID(session["principal"]["id"])

        async def prepare() -> datetime:
            engine = create_database_engine()
            try:
                return await _prepare(
                    create_session_factory(engine), principal_id, moment
                )
            finally:
                await engine.dispose()

        anchor = asyncio.run(prepare())
        # The keys stay in memory and are revoked below.
        keys: dict[str, str] = {}
        expiry = (moment + KEY_LIFETIME).isoformat()
        for project in PROJECTS:
            data, _ = _request(
                host,
                port,
                "POST",
                f"/v1/projects/{project.id}/ingest-keys",
                201,
                headers=headers,
                payload={"expires_at": expiry},
            )
            created = json.loads(data)
            keys[str(project.id)] = created["key"]
            key_ids[str(project.id)] = created["public_id"]
        reports = []
        for index, project in enumerate(PROJECTS):
            accepted = duplicates = spans = 0
            batches = build_batches(index, anchor)
            for batch in batches:
                data, _ = _request(
                    host,
                    port,
                    "POST",
                    "/v1/ingest",
                    200,
                    headers={"Authorization": f"Bearer {keys[str(project.id)]}"},
                    payload=batch,
                )
                ack = json.loads(data)
                accepted += ack["accepted"]
                duplicates += ack["duplicates"]
                spans += len(batch["spans"])
            if accepted + duplicates != spans:
                raise SeedError("The API acknowledged an unexpected span count.")
            reports.append(
                ProjectReport(project.name, len(batches), spans, accepted, duplicates)
            )
        return reports
    finally:
        # Best effort: a key that cannot be revoked still expires on its own.
        for project_id, public_id in key_ids.items():
            try:
                _request(
                    host,
                    port,
                    "POST",
                    f"/v1/projects/{project_id}/ingest-keys/{public_id}/revoke",
                    200,
                    headers=headers,
                )
            except (SeedError, OSError, HTTPException):
                print(
                    "Warning: an ingest key could not be revoked and expires "
                    "within ten minutes.",
                    file=sys.stderr,
                )
        try:
            _request(host, port, "DELETE", "/v1/session", 204, headers=headers)
        except (SeedError, OSError, HTTPException):
            pass


# --------------------------------------------------------------------- CLI


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.seed", description="Load synthetic traces for two projects."
    )
    parser.add_argument("--api-url", default=DEFAULT_API_URL)
    parser.add_argument("--username", help="administrator; prompts when omitted")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        # Check the targets before asking for a password.
        check_api_target(args.api_url)
        check_database_target()
        if not sys.stdin.isatty():
            raise SeedError("Run the seed in a private interactive terminal.")
        username = args.username
        if not username:
            username = input("Local administrator [local-admin]: ").strip()
            username = username or "local-admin"
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                password = getpass.getpass("Local administrator password: ")
            except getpass.GetPassWarning:
                raise SeedError(
                    "A terminal with hidden password input is required."
                ) from None
        reports = seed(args.api_url, username, password)
    except SeedError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except (
        OSError,
        HTTPException,
        CookieError,
        ValueError,
        KeyError,
        StopIteration,
        TypeError,
        SQLAlchemyError,
    ):
        print("error: could not seed the local stack.", file=sys.stderr)
        return 1
    print(f"Seeded {len(reports)} synthetic projects.")
    for report in reports:
        print(
            f"- {report.name}: {report.traces} traces, {report.spans} spans "
            f"({report.accepted} new, {report.duplicates} already present)"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
