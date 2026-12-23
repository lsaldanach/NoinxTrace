"""Exercise trace reads and scoped graph links against disposable PostgreSQL 16."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import sqlalchemy as sa
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.sessions import session_digest
from app.db.models import BrowserSession, Membership, Principal, Project, Span, Trace
from app.db.session import create_session_factory
from app.ingest.storage import commit_batch
from app.ingest.validation import Batch
from app.main import create_app
from app.read.cursors import UTC, utc_text

PATH = "/v1/traces"
ORIGIN = "https://dashboard.test"
AT = datetime(2026, 1, 15, 18, 0, tzinfo=UTC)
DAY = timedelta(days=1)
PAGE_WINDOW = {
    "started_from": utc_text(AT - DAY),
    "started_before": utc_text(AT + 2 * DAY),
}


@asynccontextmanager
async def endpoint(url, settings, peppers):
    engine = create_async_engine(url, hide_parameters=True)
    sessions = create_session_factory(engine)
    try:
        project_a, project_b, actor = uuid4(), uuid4(), uuid4()
        now = datetime.now(UTC)
        # A synthetic, pre-issued browser session exercises the real auth lookup.
        token = "A" * 43
        async with sessions.begin() as db:
            db.add_all(
                [
                    Project(id=project, name="Synthetic")
                    for project in (project_a, project_b)
                ]
            )
            db.add(
                Principal(
                    id=actor,
                    username="synthetic-reader",
                    password_hash="$argon2id$fixture",
                    created_at=now,
                )
            )
            await db.flush()
            db.add(
                Membership(
                    principal_id=actor,
                    project_id=project_a,
                    role="viewer",
                    created_at=now,
                )
            )
            db.add(
                BrowserSession(
                    token_digest=session_digest(token),
                    principal_id=actor,
                    created_at=now,
                    last_seen_at=now,
                    expires_at=now + DAY,
                )
            )
        app = create_app(settings=settings, peppers=peppers, session_factory=sessions)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url=ORIGIN
        ) as client:
            client.cookies.set(settings.session_cookie_name, token)
            yield client, sessions, project_a, project_b
    finally:
        await engine.dispose()


def list_ids(response):
    assert response.status_code == 200
    return [UUID(row["trace_id"]) for row in response.json()["traces"]]


def error(response, status, code):
    assert response.status_code == status
    assert response.json() == {
        "code": code,
        "request_id": response.headers["x-request-id"],
    }


def span(trace_id, span_id, *, parent=None, start=AT, **extra):
    return {
        "trace_id": str(trace_id),
        "span_id": str(span_id),
        "parent_span_id": str(parent) if parent is not None else None,
        "started_at": utc_text(start),
        "name": "Synthetic span",
        "kind": "model",
        "status": "success",
        "duration_ns": 4,
        "capture_policy_version": 1,
        **extra,
    }


async def write_spans(sessions, project, *spans):
    await commit_batch(sessions, project, Batch(str(uuid4()), list(spans)))


def test_pg_trace_keyset_ties_insertions_tampering_and_limits(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with endpoint(migrated_database, auth_settings(), peppers) as (
            client,
            sessions,
            project,
            foreign,
        ):
            low, middle, high, newest = (UUID(int=n) for n in (10, 20, 30, 40))
            async with sessions.begin() as db:
                db.add_all(
                    [
                        Trace(project_id=project, trace_id=value, started_at=AT)
                        for value in (low, high)
                    ]
                )
                db.add(Trace(project_id=foreign, trace_id=middle, started_at=AT))
            params = {"project_id": str(project), **PAGE_WINDOW, "limit": "1"}
            first = await client.get(PATH, params=params)
            assert list_ids(first) == [high]
            cursor = first.json()["next_cursor"]
            assert cursor
            continuation = {**params, "cursor": cursor}

            async with sessions.begin() as writer:
                writer.add_all(
                    [
                        Trace(project_id=project, trace_id=middle, started_at=AT),
                        Trace(project_id=project, trace_id=newest, started_at=AT + DAY),
                    ]
                )
                await writer.flush()
                assert list_ids(await client.get(PATH, params=continuation)) == [low]

            second = await client.get(PATH, params=continuation)
            assert list_ids(second) == [middle]
            third = await client.get(
                PATH, params={**params, "cursor": second.json()["next_cursor"]}
            )
            assert list_ids(third) == [low] and third.json()["next_cursor"] is None
            assert list_ids(await client.get(PATH, params=params)) == [newest]

            changed = ("A" if cursor[0] != "A" else "B") + cursor[1:]
            error(
                await client.get(PATH, params={**params, "cursor": changed}),
                400,
                "malformed_json",
            )
            error(
                await client.get(PATH, params={**continuation, "status": "error"}),
                400,
                "malformed_json",
            )
            error(
                await client.get(PATH, params={**params, "limit": "101"}),
                400,
                "malformed_json",
            )
            async with sessions.begin() as db:
                db.add_all(
                    [
                        Trace(project_id=project, trace_id=UUID(int=n), started_at=AT)
                        for n in range(100, 201)
                    ]
                )
            max_page = await client.get(PATH, params={**params, "limit": "100"})
            assert len(list_ids(max_page)) == 100 and max_page.json()["next_cursor"]

    asyncio.run(exercise())


def test_pg_trace_filters_match_a_single_scoped_span(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with endpoint(migrated_database, auth_settings(), peppers) as (
            client,
            sessions,
            project,
            foreign,
        ):
            match, split, outside = (UUID(int=n) for n in range(1, 4))
            a, b, c, d = (uuid4() for _ in range(4))
            model = "synthetic-model"
            attrs = {"environment": "qa", "service.name": "example", "extra": "other"}
            await write_spans(
                sessions,
                project,
                span(match, a, status="error", model=model, attributes=attrs),
                span(split, b, status="error"),
                span(split, c, model=model),
                span(outside, d, start=AT + DAY, status="error", model=model),
            )
            await write_spans(
                sessions, foreign, span(split, a, status="error", model=model)
            )
            async with sessions.begin() as db:
                # Ingestion drops incoming attributes. Cover containment on legacy
                # metadata and keep the freshly written candidate unmodified.
                assert (
                    await db.scalar(
                        sa.select(Span.attributes).where(
                            Span.project_id == project, Span.span_id == a
                        )
                    )
                    is None
                )
                await db.execute(
                    sa.update(Span)
                    .where(Span.project_id == project, Span.span_id.in_([a, c, d]))
                    .values(attributes=attrs)
                )
                await db.execute(
                    sa.update(Span)
                    .where(Span.project_id == foreign)
                    .values(attributes=attrs)
                )

            params = {
                "project_id": str(project),
                "started_from": utc_text(AT),
                "started_before": utc_text(AT + DAY),
            }
            assert list_ids(
                await client.get(PATH, params={**params, "status": "error"})
            ) == [split, match]
            assert list_ids(
                await client.get(PATH, params={**params, "model": model})
            ) == [split, match]
            structured = {
                **params,
                "attributes": '{"environment":"qa","service.name":"example"}',
            }
            assert list_ids(await client.get(PATH, params=structured)) == [split, match]
            assert list_ids(
                await client.get(
                    PATH, params={**structured, "model": model, "status": "error"}
                )
            ) == [match]
            mismatch = await client.get(
                PATH, params={**params, "attributes": '{"environment":"QA"}'}
            )
            assert list_ids(mismatch) == []
            denied = await client.get(
                PATH, params={**params, "attributes": '{"extra":"other"}'}
            )
            error(denied, 400, "malformed_json")

    asyncio.run(exercise())


def test_pg_trace_details_scope_links_redact_and_recheck_membership(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with endpoint(migrated_database, auth_settings(), peppers) as (
            client,
            sessions,
            project,
            foreign,
        ):
            trace, sibling, foreign_only = (uuid4() for _ in range(3))
            child, missing, root, cross_trace, late = (
                UUID(int=n) for n in (10, 20, 30, 40, 50)
            )
            marker = "synthetic-private-marker"
            await write_spans(
                sessions,
                project,
                span(
                    trace,
                    child,
                    parent=root,
                    input={"state": "captured", "value": marker},
                ),
                span(trace, missing, parent=late, output={"state": "omitted"}),
                span(trace, root),
                span(trace, cross_trace, parent=UUID(int=60)),
                span(sibling, UUID(int=60)),
            )
            await write_spans(
                sessions,
                foreign,
                span(trace, child, name="Foreign version of the same span"),
                span(trace, late),
                span(foreign_only, uuid4()),
            )
            async with sessions.begin() as db:
                # Pre-policy rows may carry extra values on both JSON fields.
                await db.execute(
                    sa.update(Span)
                    .where(Span.project_id == project, Span.span_id == child)
                    .values(
                        input={"state": "masked", "value": marker},
                        output={"state": "truncated", "value": marker},
                        attributes={"private": marker},
                        events=[
                            {
                                "name": "queued",
                                "offset_ns": 1,
                                "attributes": {"private": marker},
                            }
                        ],
                        error={"code": "SAFE_CODE", "message": marker},
                    )
                )
                await db.execute(
                    sa.update(Span)
                    .where(Span.project_id == project, Span.span_id == cross_trace)
                    .values(
                        events=[
                            {
                                "name": "oversize",
                                "offset_ns": 1,
                                "attributes": {"private": marker * 2048},
                            }
                        ],
                        input={"state": {"private": marker * 2048}},
                        error={"code": marker * 2048, "class": True},
                    )
                )

            url = f"{PATH}/{trace}"
            params = {"project_id": str(project), "limit": "2"}
            first = await client.get(url, params=params)
            assert first.status_code == 200
            assert marker not in first.text and "Foreign version" not in first.text
            body = first.json()
            assert body["trace"]["partial"] and body["trace"]["graph_checked"]
            assert body["trace"]["span_count"] == 4
            linked, orphan = body["spans"]
            assert linked["span_id"] == str(child) and linked["parent_span_id"] == str(
                root
            )
            assert linked["parent_missing"] is False
            assert linked["input"] == linked["output"] == {"state": "masked"}
            assert linked["events"] == [{"name": "queued", "offset_ns": 1}]
            assert linked["error"] == {"code": "SAFE_CODE"}
            assert orphan["span_id"] == str(missing) and orphan[
                "parent_span_id"
            ] == str(late)
            assert orphan["parent_missing"] is True and orphan["output"] == {
                "state": "omitted"
            }

            following = {**params, "cursor": body["next_cursor"]}
            second = await client.get(url, params=following)
            assert second.status_code == 200
            assert second.json()["next_cursor"] is None
            assert [row["span_id"] for row in second.json()["spans"]] == [
                str(root),
                str(cross_trace),
            ]
            cross_trace_span = second.json()["spans"][1]
            assert cross_trace_span["parent_missing"] is True
            assert cross_trace_span["input"] is None
            assert cross_trace_span["events"] is None
            assert cross_trace_span["error"] is None
            error(
                await client.get(f"{PATH}/{sibling}", params=following),
                400,
                "malformed_json",
            )
            for path, project_id in (
                (PATH, foreign),
                (PATH, uuid4()),
                (url, foreign),
                (f"{PATH}/{foreign_only}", project),
                (f"{PATH}/{uuid4()}", project),
            ):
                error(
                    await client.get(path, params={"project_id": str(project_id)}),
                    404,
                    "forbidden",
                )

            error(
                await client.get(url, params={**params, "limit": "101"}),
                400,
                "malformed_json",
            )
            await write_spans(sessions, project, span(trace, late))
            resolved = await client.get(url, params=params)
            assert (
                resolved.status_code == 200
                and not resolved.json()["spans"][1]["parent_missing"]
            )
            async with sessions.begin() as db:
                await db.execute(
                    sa.delete(Membership).where(Membership.project_id == project)
                )
            error(await client.get(url, params=following), 404, "forbidden")

    asyncio.run(exercise())
