"""Prove search never exposes hidden, deleted or foreign text (PostgreSQL 16).

Spans go through the real ingestion path, so the projection is the one the
server maintains. Every marker below is synthetic.
"""

import asyncio
import logging
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.sessions import csrf_token, session_digest
from app.db.models import (
    BrowserSession,
    Membership,
    Principal,
    Project,
    Span,
    SpanSearchText,
    Trace,
)
from app.db.session import create_session_factory
from app.ingest.search_text import set_search_enabled
from app.ingest.storage import commit_batch
from app.ingest.validation import Batch
from app.main import create_app
from app.read import search as search_module
from app.read.cursors import UTC, utc_text

PATH = "/v1/traces/search"
ORIGIN = "https://dashboard.test"
AT = datetime(2026, 1, 15, 18, 0, tzinfo=UTC)
DAY = timedelta(days=1)
WINDOW = {
    "started_from": utc_text(AT - DAY),
    "started_before": utc_text(AT + 2 * DAY),
}
TOKEN = "A" * 43


@asynccontextmanager
async def endpoint(url, settings, peppers):
    """Projects: A and B opted in, N not opted in, D opted in without membership."""
    engine = create_async_engine(url, hide_parameters=True)
    sessions = create_session_factory(engine)
    try:
        ids = {name: uuid4() for name in ("a", "b", "n", "d")}
        actor, now = uuid4(), datetime.now(UTC)
        async with sessions.begin() as db:
            db.add_all(
                Project(id=ids[name], name="Synthetic", search_text_enabled=name != "n")
                for name in ids
            )
            db.add(
                Principal(
                    id=actor,
                    username="synthetic-operator",
                    password_hash="$argon2id$fixture",
                    created_at=now,
                )
            )
            await db.flush()
            db.add_all(
                Membership(
                    principal_id=actor,
                    project_id=ids[name],
                    role="operator",
                    created_at=now,
                )
                for name in ("a", "b", "n")
            )
            db.add(
                BrowserSession(
                    token_digest=session_digest(TOKEN),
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
            client.cookies.set(settings.session_cookie_name, TOKEN)
            yield client, sessions, ids, actor
    finally:
        await engine.dispose()


async def search(client, project, **body):
    body.setdefault("terms", ["placeholder"])
    return await client.post(
        PATH,
        params={"project_id": str(project)},
        json={**WINDOW, **body},
        headers={"Origin": ORIGIN, "X-CSRF-Token": csrf_token(TOKEN)},
    )


def hit_ids(response):
    assert response.status_code == 200, response.text
    return [UUID(hit["span_id"]) for hit in response.json()["hits"]]


def span(span_id, *, trace_id=None, start=AT, **extra):
    return {
        "trace_id": str(trace_id or uuid4()),
        "span_id": str(span_id),
        "parent_span_id": None,
        "started_at": utc_text(start),
        "name": "Synthetic span",
        "kind": "model",
        "status": "success",
        "duration_ns": 4,
        "capture_policy_version": 1,
        **extra,
    }


def captured(value):
    return {"state": "captured", "value": value}


async def write(sessions, project, *spans):
    await commit_batch(sessions, project, Batch(str(uuid4()), list(spans)))


async def projected(sessions, project=None):
    async with sessions() as db:
        query = sa.select(SpanSearchText.span_id, SpanSearchText.field)
        if project is not None:
            query = query.where(SpanSearchText.project_id == project)
        return set((await db.execute(query)).tuples().all())


def test_pg_projection_keeps_only_opted_in_captured_text(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with endpoint(migrated_database, auth_settings(), peppers) as (
            client,
            sessions,
            ids,
            _,
        ):
            a, n = ids["a"], ids["n"]
            visible, hidden = uuid4(), uuid4()
            masked, omitted, secret, unreported = (uuid4() for _ in range(4))
            await write(
                sessions,
                a,
                span(
                    visible,
                    input=captured({"role": "user", "content": "quickfox prompt"}),
                    output={"state": "truncated", "value": "lazydog reply"},
                ),
                span(masked, input={"state": "masked"}, output={"state": "masked"}),
                span(omitted, input={"state": "omitted"}),
                span(
                    secret,
                    input=captured("credential sk-" + "Ab1" * 12 + " leakword"),
                    output=captured("fine outputword"),
                ),
                span(unreported),
            )
            assert await projected(sessions, a) == {
                (visible, "input"),
                (visible, "output"),
                (secret, "output"),
            }
            # The span row never holds the value, so the projection is the only copy.
            async with sessions() as db:
                stored = await db.scalars(
                    sa.select(
                        sa.cast(Span.input, sa.Text) + sa.cast(Span.output, sa.Text)
                    ).where(Span.project_id == a, Span.span_id == visible)
                )
                assert "quickfox" not in stored.one()

            # A project that has not opted in keeps nothing and answers 404.
            await write(sessions, n, span(hidden, input=captured("quickfox prompt")))
            assert await projected(sessions, n) == set()
            for project in (n, ids["d"]):
                response = await search(client, project, terms=["quickfox"])
                assert response.status_code == 404
                assert response.json()["code"] == "forbidden"

            found = await search(client, a, terms=["quickfox"])
            assert hit_ids(found) == [visible]
            assert found.json()["hits"][0]["matches"] == [
                {"field": "input", "snippet": "user quickfox prompt"}
            ]
            assert hit_ids(await search(client, a, terms=["lazydog"])) == [visible]
            assert (
                hit_ids(await search(client, a, terms=["lazydog"], fields=["input"]))
                == []
            )
            assert hit_ids(await search(client, a, terms=["leakword"])) == []
            assert hit_ids(await search(client, a, terms=["outputword"])) == [secret]
            assert hit_ids(await search(client, a, terms=["Quickfox", "PROMPT"])) == [
                visible
            ]
            # A phrase keeps its word order. Every term must match inside one field.
            assert hit_ids(await search(client, a, terms=["prompt quickfox"])) == []
            assert hit_ids(await search(client, a, terms=["quickfox", "prompt"])) == [
                visible
            ]
            assert hit_ids(await search(client, a, terms=["quickfox", "lazydog"])) == []

    asyncio.run(exercise())


def test_pg_legacy_span_values_and_foreign_projects_never_hit(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with endpoint(migrated_database, auth_settings(), peppers) as (
            client,
            sessions,
            ids,
            _,
        ):
            a, b, d = ids["a"], ids["b"], ids["d"]
            mine, theirs, outsider, legacy = (uuid4() for _ in range(4))
            await write(sessions, a, span(mine, input=captured("sharedword mine")))
            await write(sessions, b, span(theirs, input=captured("sharedword theirs")))
            await write(
                sessions, d, span(outsider, input=captured("sharedword stranger"))
            )
            # A pre-policy row can hold a value in the span itself. It was never
            # projected, so it is invisible to search.
            await write(sessions, a, span(legacy))
            async with sessions.begin() as db:
                await db.execute(
                    sa.update(Span)
                    .where(Span.project_id == a, Span.span_id == legacy)
                    .values(input=captured("legacyword shared"))
                )

            assert hit_ids(await search(client, a, terms=["sharedword"])) == [mine]
            assert hit_ids(await search(client, b, terms=["sharedword"])) == [theirs]
            assert hit_ids(await search(client, a, terms=["theirs"])) == []
            assert hit_ids(await search(client, a, terms=["legacyword"])) == []
            denied = await search(client, d, terms=["sharedword"])
            assert denied.status_code == 404
            assert "stranger" not in denied.text

            # A span ID reused in another project stays in its own project.
            await write(sessions, b, span(mine, input=captured("reusedword")))
            assert hit_ids(await search(client, a, terms=["reusedword"])) == []
            assert hit_ids(await search(client, b, terms=["reusedword"])) == [mine]

            # The projection cannot point a span at another project's row.
            async with sessions() as db:
                try:
                    await db.execute(
                        sa.insert(SpanSearchText).values(
                            project_id=b,
                            span_id=legacy,
                            field="input",
                            trace_id=uuid4(),
                            started_at=AT,
                            body="forged",
                        )
                    )
                except DBAPIError as error:
                    assert error.orig.sqlstate == "23503"
                else:
                    raise AssertionError("foreign span reference was accepted")

    asyncio.run(exercise())


def test_pg_deleted_spans_and_disabled_projects_stop_matching(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with endpoint(migrated_database, auth_settings(), peppers) as (
            client,
            sessions,
            ids,
            _,
        ):
            a, b = ids["a"], ids["b"]
            doomed, kept, other = uuid4(), uuid4(), uuid4()
            await write(
                sessions,
                a,
                span(doomed, input=captured("removable text")),
                span(kept, input=captured("removable text")),
            )
            await write(sessions, b, span(other, input=captured("removable text")))
            assert set(hit_ids(await search(client, a, terms=["removable"]))) == {
                doomed,
                kept,
            }

            async with sessions.begin() as db:
                await db.execute(
                    sa.delete(Span).where(Span.project_id == a, Span.span_id == doomed)
                )
            assert hit_ids(await search(client, a, terms=["removable"])) == [kept]
            assert await projected(sessions, a) == {(kept, "input")}

            # Turning search off removes every row of that project, and only its own.
            assert await set_search_enabled(sessions, a, False)
            assert await projected(sessions, a) == set()
            assert await projected(sessions, b) == {(other, "input")}
            assert (await search(client, a, terms=["removable"])).status_code == 404
            await write(sessions, a, span(uuid4(), input=captured("removable late")))
            assert await projected(sessions, a) == set()

            # Re-enabling does not resurrect purged text.
            assert await set_search_enabled(sessions, a, True)
            assert hit_ids(await search(client, a, terms=["removable"])) == []
            fresh = uuid4()
            await write(sessions, a, span(fresh, input=captured("removable fresh")))
            assert hit_ids(await search(client, a, terms=["removable"])) == [fresh]
            assert hit_ids(await search(client, b, terms=["removable"])) == [other]
            assert not await set_search_enabled(sessions, uuid4(), True)

    asyncio.run(exercise())


def test_pg_search_pages_by_keyset_and_respects_the_window(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with endpoint(migrated_database, auth_settings(), peppers) as (
            client,
            sessions,
            ids,
            _,
        ):
            a = ids["a"]
            tied = [uuid4() for _ in range(5)]
            early, late = uuid4(), uuid4()
            await write(
                sessions,
                a,
                *(span(value, input=captured("paging marker")) for value in tied),
                span(early, start=AT - 5 * DAY, input=captured("paging marker")),
                span(late, start=AT + 5 * DAY, input=captured("paging marker")),
            )
            params = {"terms": ["paging marker"], "limit": 2}
            seen, cursor, pages = [], None, 0
            while True:
                body = params | ({"cursor": cursor} if cursor else {})
                response = await search(client, a, **body)
                seen += hit_ids(response)
                pages += 1
                cursor = response.json()["next_cursor"]
                if cursor is None:
                    break
            assert pages == 3
            assert seen == sorted(tied, reverse=True)

            wide = await search(
                client,
                a,
                terms=["paging marker"],
                started_from=utc_text(AT - 10 * DAY),
                started_before=utc_text(AT + 10 * DAY),
            )
            assert set(hit_ids(wide)) == {*tied, early, late}
            assert hit_ids(wide)[0] == late  # newest first

            # A cursor is bound to its terms, fields, project and window.
            first = await search(client, a, terms=["paging marker"], limit=1)
            cursor = first.json()["next_cursor"]
            for changed in (
                {"terms": ["paging"]},
                {"fields": ["input"]},
                {"started_from": utc_text(AT - 2 * DAY)},
            ):
                body = {"terms": ["paging marker"], "limit": 1, "cursor": cursor}
                response = await search(client, a, **(body | changed))
                assert response.status_code == 400
            foreign = await search(
                client, ids["b"], terms=["paging marker"], limit=1, cursor=cursor
            )
            assert foreign.status_code == 400

    asyncio.run(exercise())


def test_pg_operator_text_is_inert_and_errors_stay_generic(
    migrated_database, auth_settings, peppers, caplog
):
    async def exercise():
        async with endpoint(migrated_database, auth_settings(), peppers) as (
            client,
            sessions,
            ids,
            _,
        ):
            a = ids["a"]
            target = uuid4()
            await write(sessions, a, span(target, input=captured("alpha beta gamma")))
            assert hit_ids(await search(client, a, terms=["alpha & beta"])) == [target]
            assert hit_ids(await search(client, a, terms=["!alpha", "beta:*"])) == [
                target
            ]
            # No prefix, wildcard, regex, boolean or JSON path syntax is honored.
            for term in (
                "alp:*",
                "alp*",
                "al.*a",
                "alpha | zzzz",
                "$.input",
                "' OR 1=1 --",
            ):
                assert hit_ids(await search(client, a, terms=[term])) == []
            for invalid in (
                {"terms": ["a" * 65]},
                {"terms": ["x"] * 9},
                {"terms": ["--"]},
                {"limit": 51},
                {
                    "started_before": utc_text(AT + 60 * DAY),
                    "started_from": WINDOW["started_from"],
                },
                {"regex": ".*"},
            ):
                response = await search(client, a, **invalid)
                assert response.status_code == 400
                assert set(response.json()) == {"code", "request_id"}

    caplog.set_level(logging.DEBUG)
    asyncio.run(exercise())
    for record in caplog.records:
        rendered = f"{record.getMessage()} {record.args} {record.exc_text}"
        for forbidden in ("alpha", "beta", "gamma", "OR 1=1"):
            assert forbidden not in rendered


def test_pg_credential_keys_and_shapes_are_never_projected(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with endpoint(migrated_database, auth_settings(), peppers) as (
            client,
            sessions,
            ids,
            _,
        ):
            a = ids["a"]
            target = uuid4()
            await write(
                sessions,
                a,
                span(
                    target,
                    input=captured(
                        {
                            "note": "visibleword",
                            "password": "hiddenpassword",
                            "headers": {
                                "Authorization": "hiddenauthvalue",
                                "x-api-key": ["hiddenapikey"],
                            },
                            "dsn": "postgres://svc:hiddenpass@db.internal/main",
                            "stripe": "sk_live_" + "Ab12" * 4,
                        }
                    ),
                    output=captured("Authorization: Basic dXNlcjpwYXNzd29yZA=="),
                ),
            )
            assert await projected(sessions, a) == {(target, "input")}
            assert hit_ids(await search(client, a, terms=["visibleword"])) == [target]
            for hidden in (
                "hiddenpassword",
                "hiddenauthvalue",
                "hiddenapikey",
                "hiddenpass",
                "dXNlcjpwYXNzd29yZA",
            ):
                assert hit_ids(await search(client, a, terms=[hidden])) == []

    asyncio.run(exercise())


def test_pg_lexeme_free_terms_are_rejected_without_a_notice(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with endpoint(migrated_database, auth_settings(), peppers) as (
            _,
            sessions,
            ids,
            _,
        ):
            a = ids["a"]
            await write(sessions, a, span(uuid4(), input=captured("alpha beta")))
            valid = search_module.parse_search(b'{"terms": ["alpha"]}')
            window = (AT - DAY, AT + DAY)
            notices = []

            def listener(_, message):
                notices.append(message.message)

            async with sessions() as db, db.begin():
                raw = await (await db.connection()).get_raw_connection()
                driver = raw.driver_connection
                driver.add_log_listener(listener)
                try:
                    # Control: phraseto_tsquery itself would quote the term in a NOTICE.
                    await db.execute(
                        sa.text("SELECT phraseto_tsquery('simple', CAST(:t AS text))"),
                        {"t": "--"},
                    )
                    assert any("lexemes" in text for text in notices)
                    notices.clear()
                    # Bypass the Python validator: the database has the last say.
                    for terms in (("--",), ("alpha", "--"), ("!!", "alpha")):
                        params = replace(valid, terms=terms)
                        with pytest.raises(search_module.InvalidTerm):
                            await search_module.search_spans(
                                db, a, window, params, None
                            )
                    found = await search_module.search_spans(db, a, window, valid, None)
                    assert found is not None and len(found[0]) == 1
                finally:
                    driver.remove_log_listener(listener)
            assert notices == []

    asyncio.run(exercise())


def test_pg_search_terms_and_snippets_are_not_logged(
    migrated_database, auth_settings, peppers, caplog
):
    marker = f"lognever{uuid4().hex}"

    async def exercise():
        async with endpoint(migrated_database, auth_settings(), peppers) as (
            client,
            sessions,
            ids,
            _,
        ):
            a = ids["a"]
            await write(sessions, a, span(uuid4(), input=captured(f"say {marker} now")))
            ok = await search(client, a, terms=[marker])
            assert ok.status_code == 200 and marker in ok.text
            await search(client, a, terms=[marker, "--"])
            await search(client, a, terms=[marker], limit=0)
            await search(client, ids["d"], terms=[marker])
            await search(client, ids["n"], terms=[marker])
            async with sessions() as db:
                # A forced statement timeout is reported without the statement.
                await db.execute(sa.text("SET statement_timeout = '1ms'"))
                try:
                    await db.execute(
                        sa.text(
                            "SELECT pg_sleep(0.05) WHERE CAST(:term AS text) <> ''"
                        ),
                        {"term": marker},
                    )
                except DBAPIError as error:
                    assert marker not in str(error)

    caplog.set_level(logging.DEBUG)
    asyncio.run(exercise())
    for record in caplog.records:
        rendered = f"{record.getMessage()} {record.args} {record.exc_text}"
        assert marker not in rendered


def test_pg_projection_constraints_grants_and_cascade(migrated_database, db_connect):
    async def exercise():
        async with db_connect(migrated_database) as connection:
            project, trace, span_id = uuid4(), uuid4(), uuid4()
            await connection.execute(
                sa.insert(Project).values(id=project, name="Synthetic")
            )
            assert (
                await connection.scalar(
                    sa.select(Project.search_text_enabled).where(Project.id == project)
                )
                is False
            )
            await connection.execute(
                sa.insert(Trace).values(
                    project_id=project, trace_id=trace, started_at=AT
                )
            )
            await connection.execute(
                sa.insert(Span).values(
                    project_id=project,
                    span_id=span_id,
                    trace_id=trace,
                    name="synthetic",
                    kind="model",
                    status="success",
                    started_at=AT,
                    duration_ns=1,
                    capture_policy_version=1,
                )
            )
            row = {
                "project_id": project,
                "span_id": span_id,
                "field": "input",
                "trace_id": trace,
                "started_at": AT,
                "body": "Generated Column Text",
            }
            await connection.execute(sa.insert(SpanSearchText).values(row))
            matched = await connection.scalar(
                sa.text(
                    "SELECT count(*) FROM span_search_text WHERE document @@ "
                    "phraseto_tsquery('simple'::regconfig, 'generated column')"
                )
            )
            assert matched == 1

            for changes, constraint in (
                ({"field": "error"}, "ck_span_search_text_field"),
                ({"field": "output", "body": ""}, "ck_span_search_text_body"),
                ({"field": "output", "body": "x" * 16385}, "ck_span_search_text_body"),
            ):
                try:
                    async with connection.begin_nested():
                        await connection.execute(
                            sa.insert(SpanSearchText).values(row | changes)
                        )
                except DBAPIError as error:
                    assert error.orig.__cause__.constraint_name == constraint
                else:
                    raise AssertionError(constraint)

            role = f"noinxtrace_runtime_{uuid4().hex}"
            await connection.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN")
            await connection.exec_driver_sql(f"GRANT USAGE ON SCHEMA public TO {role}")
            await connection.exec_driver_sql(
                f"GRANT SELECT, INSERT ON span_search_text TO {role}"
            )
            await connection.exec_driver_sql(f"GRANT SELECT ON projects TO {role}")
            await connection.exec_driver_sql(f"SET LOCAL ROLE {role}")
            assert (
                await connection.scalar(
                    sa.text("SELECT count(*) FROM span_search_text")
                )
                == 1
            )
            await connection.execute(
                insert(SpanSearchText)
                .values(row | {"field": "output"})
                .on_conflict_do_nothing()
            )
            for statement in (
                sa.update(SpanSearchText).values(body="changed"),
                sa.delete(SpanSearchText),
                sa.update(Project).values(search_text_enabled=True),
                sa.text("TRUNCATE span_search_text"),
            ):
                try:
                    async with connection.begin_nested():
                        await connection.execute(statement)
                except DBAPIError as error:
                    assert error.orig.sqlstate == "42501"
                else:
                    raise AssertionError(str(statement))
            await connection.exec_driver_sql("RESET ROLE")
            # Removing the span removes its text through the foreign key.
            await connection.execute(sa.delete(Span).where(Span.span_id == span_id))
            assert (
                await connection.scalar(
                    sa.text("SELECT count(*) FROM span_search_text")
                )
                == 0
            )
            await connection.rollback()

    asyncio.run(exercise())
