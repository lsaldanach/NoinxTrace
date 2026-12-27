"""Dataset transactions, lineage and runtime privileges on PostgreSQL 16."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app import datasets
from app.core.sessions import csrf_token, session_digest
from app.dataset_validation import RevisionRequest
from app.db.models import (
    BrowserSession,
    Dataset,
    DatasetCaptureContent,
    DatasetCase,
    DatasetRevision,
    Membership,
    Principal,
    Project,
    Span,
)
from app.db.session import create_session_factory
from app.ingest.search_text import set_search_enabled
from app.ingest.storage import commit_batch
from app.ingest.validation import Batch
from app.main import create_app
from app.read.cursors import utc_text

ORIGIN = "https://dashboard.test"
TOKEN = "A" * 43
HEADERS = {"Origin": ORIGIN, "X-CSRF-Token": csrf_token(TOKEN)}
ROOT = "/v1/datasets"
SYNTHETIC = {
    "provenance": "synthetic",
    "input": {"question": "fixture"},
    "expected_output": None,
}


@asynccontextmanager
async def dashboard(url, settings, peppers):
    engine = create_async_engine(url, hide_parameters=True)
    sessions = create_session_factory(engine)
    projects = {name: uuid4() for name in ("a", "b", "viewer", "stranger")}
    actor, now = uuid4(), datetime.now(UTC)
    try:
        async with sessions.begin() as db:
            db.add_all(
                Project(id=project, name="Synthetic project", search_text_enabled=True)
                for project in projects.values()
            )
            db.add(
                Principal(
                    id=actor,
                    username="synthetic-owner",
                    password_hash="$argon2id$fixture",
                    created_at=now,
                )
            )
            await db.flush()
            db.add_all(
                Membership(
                    principal_id=actor,
                    project_id=project,
                    role="viewer" if name == "viewer" else "operator",
                    created_at=now,
                )
                for name, project in projects.items()
                if name != "stranger"
            )
            db.add(
                BrowserSession(
                    token_digest=session_digest(TOKEN),
                    principal_id=actor,
                    created_at=now,
                    expires_at=now + timedelta(days=1),
                    last_seen_at=now,
                )
            )
        app = create_app(settings=settings, peppers=peppers, session_factory=sessions)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url=ORIGIN
        ) as client:
            client.cookies.set(settings.session_cookie_name, TOKEN)
            yield client, sessions, projects, actor
    finally:
        await engine.dispose()


async def post_dataset(client, project):
    return await client.post(
        ROOT, params=scope(project), headers=HEADERS, json={"name": "Synthetic cases"}
    )


async def new_dataset(client, project):
    response = await post_dataset(client, project)
    assert response.status_code == 201, response.text
    return f"{ROOT}/{response.json()['dataset_id']}/revisions"


def scope(project):
    return {"project_id": str(project)}


async def set_runtime_role(connection):
    role = f"noinxtrace_runtime_{uuid4().hex}"
    await connection.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN")
    await connection.exec_driver_sql(f"GRANT USAGE ON SCHEMA public TO {role}")
    await connection.exec_driver_sql(
        "GRANT SELECT, INSERT ON datasets, dataset_cases, "
        f"dataset_capture_content TO {role}"
    )
    await connection.exec_driver_sql(
        f"GRANT SELECT ON dataset_revisions, projects, spans, span_search_text TO {role}"
    )
    await connection.exec_driver_sql(
        "GRANT INSERT (id, project_id, dataset_id, version, case_count) "
        f"ON dataset_revisions TO {role}"
    )
    await connection.exec_driver_sql(f"SET LOCAL ROLE {role}")


async def publish(client, project, path, version, *cases):
    return await client.post(
        path,
        params=scope(project),
        headers=HEADERS,
        json={"version": version, "cases": cases},
    )


async def capture_source(
    sessions, project, *, span_id=None, trace_id=None, masked=False, omitted=False
):
    trace_id, span_id = trace_id or uuid4(), span_id or uuid4()
    span = {
        "trace_id": str(trace_id),
        "span_id": str(span_id),
        "parent_span_id": None,
        "started_at": utc_text(datetime.now(UTC)),
        "name": "Synthetic model",
        "kind": "model",
        "status": "success",
        "duration_ns": 1,
        "capture_policy_version": 1,
        "input": {
            "state": "captured",
            "value": {
                "message": ["synthetic prompt", "[masked]"],
                "api_key": {"nested": "secret-fixture-marker"},
                "extra": "Bearer " + "SyntheticA0" * 2,
            },
        },
        "output": {"state": "captured", "value": "synthetic output"},
    }
    if masked or omitted:
        span["output"] = {"state": "masked" if masked else "omitted"}
    await commit_batch(sessions, project, Batch(str(uuid4()), [span]))
    return {
        "provenance": "capture",
        "source_trace_id": str(trace_id),
        "source_span_id": str(span_id),
    }


@pytest.mark.parametrize("quota", ["datasets", "revisions"])
def test_project_quota_serializes_the_last_slot(
    migrated_database, auth_settings, peppers, monkeypatch, quota
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as (
            client,
            sessions,
            projects,
            _,
        ):
            project, other = projects["a"], projects["b"]
            if quota == "datasets":
                monkeypatch.setattr(datasets, "MAX_DATASETS_PER_PROJECT", 2)
                await new_dataset(client, project)
                attempts = [post_dataset(client, project) for _ in range(2)]
                model = Dataset
            else:
                monkeypatch.setattr(datasets, "MAX_REVISIONS_PER_PROJECT", 2)
                first = await new_dataset(client, project)
                second = await new_dataset(client, project)
                assert (
                    await publish(client, project, first, 1, SYNTHETIC)
                ).status_code == 201
                attempts = [
                    publish(client, project, second, version, SYNTHETIC)
                    for version in (1, 2)
                ]
                model = DatasetRevision

            barrier = asyncio.Barrier(2)
            lock = datasets.lock_search_project

            async def simultaneous(db, project_id, *, shared):
                await asyncio.wait_for(barrier.wait(), timeout=5)
                await lock(db, project_id, shared=shared)

            with monkeypatch.context() as patch:
                patch.setattr(datasets, "lock_search_project", simultaneous)
                results = await asyncio.gather(*attempts)
            assert sorted(result.status_code for result in results) == [201, 429]
            limited = next(result for result in results if result.status_code == 429)
            assert limited.json() == {
                "code": "rate_limited",
                "request_id": limited.headers["x-request-id"],
            }
            assert limited.headers["retry-after"] == "5"

            if quota == "datasets":
                assert (await post_dataset(client, project)).status_code == 429
                await new_dataset(client, other)
            else:
                assert (
                    await publish(client, project, first, 2, SYNTHETIC)
                ).status_code == 429
                duplicate = await publish(client, project, first, 1, SYNTHETIC)
                assert duplicate.status_code == 409
                assert duplicate.json()["code"] == "revision_conflict"
                foreign = await publish(client, other, first, 1, SYNTHETIC)
                assert foreign.status_code == 404
                other_path = await new_dataset(client, other)
                assert (
                    await publish(client, other, other_path, 1, SYNTHETIC)
                ).status_code == 201

            async with sessions() as db:
                for project_id, expected in ((project, 2), (other, 1)):
                    assert (
                        await db.scalar(
                            sa.select(sa.func.count())
                            .select_from(model)
                            .where(model.project_id == project_id)
                        )
                        == expected
                    )

    asyncio.run(exercise())


def test_concurrent_revision_writes_commit_one_complete_version(
    migrated_database, auth_settings, peppers, monkeypatch
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as (
            client,
            sessions,
            projects,
            _,
        ):
            project = projects["a"]
            path = await new_dataset(client, project)
            original = datasets.create_revision
            barrier = asyncio.Barrier(2)

            async def simultaneous(*args):
                await asyncio.wait_for(barrier.wait(), timeout=5)
                return await original(*args)

            with monkeypatch.context() as patch:
                patch.setattr(datasets, "create_revision", simultaneous)
                attempts = await asyncio.gather(
                    publish(client, project, path, 1, SYNTHETIC),
                    publish(
                        client,
                        project,
                        path,
                        1,
                        {**SYNTHETIC, "input": "other candidate"},
                    ),
                )
            assert sorted(result.status_code for result in attempts) == [201, 409]
            winner = next(
                result.json() for result in attempts if result.status_code == 201
            )
            loser = next(
                result.json() for result in attempts if result.status_code == 409
            )
            assert loser["code"] == "revision_conflict"
            revision = await client.get(
                f"{path}/{winner['revision_id']}", params=scope(project)
            )
            assert revision.status_code == 200
            assert revision.json()["cases"][0]["expected_output"] is None
            assert len(revision.json()["cases"]) == 1
            async with sessions() as db:
                assert (
                    await db.scalar(
                        sa.select(sa.func.count()).select_from(DatasetRevision)
                    )
                    == 1
                )
                assert (
                    await db.scalar(sa.select(sa.func.count()).select_from(DatasetCase))
                    == 1
                )
            second = await publish(client, project, path, 2, SYNTHETIC)
            assert second.status_code == 201
            assert second.json()["revision_id"] != winner["revision_id"]

    asyncio.run(exercise())


def test_missing_foreign_and_unavailable_sources_are_indistinguishable(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as (
            client,
            sessions,
            projects,
            _,
        ):
            a, b = projects["a"], projects["b"]
            path = await new_dataset(client, a)
            b_path = await new_dataset(client, b)
            foreign = await capture_source(sessions, b)
            local = await capture_source(sessions, a)
            masked = await capture_source(sessions, a, masked=True)
            omitted = await capture_source(sessions, a, omitted=True)
            for invalid in (
                foreign,
                masked,
                omitted,
                {**local, "source_trace_id": str(uuid4())},
                {**local, "source_span_id": str(uuid4())},
            ):
                response = await publish(client, a, path, 1, SYNTHETIC, invalid)
                assert (response.status_code, response.json()["code"]) == (
                    404,
                    "forbidden",
                )
            for wrong_project in (b, projects["stranger"], projects["viewer"], uuid4()):
                response = await publish(client, wrong_project, path, 1, SYNTHETIC)
                assert (response.status_code, response.json()["code"]) == (
                    404,
                    "forbidden",
                )
            await set_search_enabled(sessions, a, False)
            response = await publish(client, a, path, 1, local)
            assert (response.status_code, response.json()["code"]) == (404, "forbidden")
            valid = await publish(client, a, path, 1, SYNTHETIC)
            assert valid.status_code == 201
            for foreign_path, project in ((path, b), (b_path, b), (b_path, a)):
                response = await client.get(
                    f"{foreign_path}/{valid.json()['revision_id']}",
                    params=scope(project),
                )
                assert (response.status_code, response.json()["code"]) == (
                    404,
                    "forbidden",
                )

    asyncio.run(exercise())


@pytest.mark.parametrize("purge", ["span", "projection"])
def test_capture_redaction_and_durable_tombstone(
    migrated_database, auth_settings, peppers, purge, db_connect
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as (
            client,
            sessions,
            projects,
            actor,
        ):
            a, b = projects["a"], projects["b"]
            path = await new_dataset(client, a)
            case = await capture_source(sessions, a)
            span_id = UUID(case["source_span_id"])
            trace_id = UUID(case["source_trace_id"])
            # The same IDs can coexist in another project.
            await capture_source(sessions, b, span_id=span_id, trace_id=trace_id)
            created = await publish(client, a, path, 1, SYNTHETIC, case)
            assert created.status_code == 201, created.text
            view = f"{path}/{created.json()['revision_id']}"
            response = await client.get(view, params=scope(a))
            assert response.status_code == 200, response.text
            original = response.json()
            assert original["cases"][1] == {
                **case,
                "position": 2,
                "lineage_status": "available",
                "input": "synthetic prompt",
                "expected_output": "synthetic output",
            }
            async with sessions.begin() as db:
                await db.execute(
                    sa.update(Membership)
                    .where(
                        Membership.project_id == a,
                        Membership.principal_id == actor,
                    )
                    .values(role="viewer")
                )
            viewer = await client.get(view, params=scope(a))
            assert viewer.status_code == 200
            assert viewer.json()["cases"][1] == {
                **case,
                "position": 2,
                "lineage_status": "available",
            }
            async with sessions.begin() as db:
                await db.execute(
                    sa.update(Membership)
                    .where(
                        Membership.project_id == a,
                        Membership.principal_id == actor,
                    )
                    .values(role="operator")
                )
            if purge == "span":
                async with sessions.begin() as db:
                    await db.execute(
                        sa.delete(Span).where(
                            Span.project_id == a, Span.span_id == span_id
                        )
                    )
            else:
                await set_search_enabled(sessions, a, False)
            tombstone = {**case, "position": 2, "lineage_status": "tombstoned"}
            response = await client.get(view, params=scope(a))
            assert response.json() == {
                **original,
                "cases": [original["cases"][0], tombstone],
            }
            async with sessions() as db:
                assert (
                    await db.scalar(
                        sa.select(sa.func.count()).select_from(DatasetCaptureContent)
                    )
                    == 0
                )
                assert (
                    await db.scalar(sa.select(sa.func.count()).select_from(DatasetCase))
                    == 2
                )
            await set_search_enabled(sessions, a, True)
            if purge == "span":
                await capture_source(sessions, a, span_id=span_id, trace_id=trace_id)
                async with db_connect(migrated_database) as connection:
                    revision_id = UUID(created.json()["revision_id"])
                    # Simulate a transaction ID reused in a logical restore.
                    await connection.execute(
                        sa.update(DatasetRevision)
                        .where(DatasetRevision.id == revision_id)
                        .values(publication_xid=sa.func.txid_current())
                    )
                    await set_runtime_role(connection)
                    with pytest.raises(DBAPIError) as denied:
                        async with connection.begin_nested():
                            await connection.execute(
                                sa.insert(DatasetCaptureContent).values(
                                    project_id=a,
                                    revision_id=revision_id,
                                    position=2,
                                    source_span_id=span_id,
                                    input="replacement input",
                                    expected_output="replacement output",
                                )
                            )
                    assert denied.value.orig.sqlstate == "23514"
                    assert "already published" in str(denied.value.orig)
            assert (await client.get(view, params=scope(a))).json()["cases"][
                1
            ] == tombstone

    asyncio.run(exercise())


def test_source_purged_during_publication_leaves_no_revision(
    migrated_database, auth_settings, peppers, monkeypatch
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as (
            client,
            sessions,
            projects,
            _,
        ):
            project = projects["a"]
            path = await new_dataset(client, project)
            case = await capture_source(sessions, project)
            original = datasets._capture_texts

            async def select_then_delete(*args):
                texts = await original(*args)
                assert texts
                async with sessions.begin() as db:
                    await db.execute(
                        sa.delete(Span).where(
                            Span.project_id == project,
                            Span.span_id == UUID(case["source_span_id"]),
                        )
                    )
                return texts

            with monkeypatch.context() as patch:
                patch.setattr(datasets, "_capture_texts", select_then_delete)
                failed = await publish(client, project, path, 1, SYNTHETIC, case)
            assert (failed.status_code, failed.json()["code"]) in {
                (404, "forbidden"),
                (409, "revision_conflict"),
            }
            recovered = await publish(client, project, path, 1, SYNTHETIC)
            assert recovered.status_code == 201
            async with sessions() as db:
                count = await db.scalar(
                    sa.select(sa.func.count()).select_from(DatasetCaptureContent)
                )
                assert count == 0

    asyncio.run(exercise())


def test_runtime_can_publish_but_cannot_extend_or_edit_a_revision(
    migrated_database, db_connect
):
    async def exercise():
        async with db_connect(migrated_database) as connection, connection.begin():
            project, dataset = uuid4(), uuid4()
            await connection.execute(
                sa.insert(Project).values(id=project, name="Synthetic")
            )
            await set_runtime_role(connection)
            await connection.execute(
                sa.insert(Dataset).values(
                    id=dataset, project_id=project, name="Fixture"
                )
            )
            payload = RevisionRequest.model_validate(
                {"version": 1, "cases": [SYNTHETIC]}
            )
            revision = await datasets.create_revision(
                connection, project, dataset, payload
            )
            assert revision is not None
            await connection.exec_driver_sql(
                "SET CONSTRAINTS check_dataset_revision_cases IMMEDIATE"
            )
            for model in (Dataset, DatasetRevision, DatasetCase, DatasetCaptureContent):
                for statement in (
                    sa.update(model).values(project_id=project),
                    sa.delete(model),
                ):
                    with pytest.raises(DBAPIError) as denied:
                        async with connection.begin_nested():
                            await connection.execute(statement)
                    assert denied.value.orig.sqlstate == "42501"
            for position, error in ((1, "23505"), (2, "23514")):
                with pytest.raises(DBAPIError) as denied:
                    async with connection.begin_nested():
                        await connection.execute(
                            sa.insert(DatasetCase).values(
                                project_id=project,
                                revision_id=revision,
                                position=position,
                                case_count=1,
                                provenance="synthetic",
                                input="fixture",
                                expected_output=sa.JSON.NULL,
                            )
                        )
                assert denied.value.orig.sqlstate == error
            with pytest.raises(DBAPIError) as denied:
                async with connection.begin_nested():
                    await connection.execute(
                        sa.insert(DatasetRevision).values(
                            id=uuid4(),
                            project_id=project,
                            dataset_id=dataset,
                            version=2,
                            case_count=1,
                        )
                    )
            assert denied.value.orig.sqlstate == "23514"
            with pytest.raises(DBAPIError) as denied:
                async with connection.begin_nested():
                    await connection.execute(
                        sa.insert(DatasetRevision).values(
                            id=uuid4(),
                            project_id=project,
                            dataset_id=dataset,
                            version=2,
                            case_count=1,
                            publication_xid=1,
                        )
                    )
            assert denied.value.orig.sqlstate == "42501"

    asyncio.run(exercise())


def test_version_cannot_commit_without_initial_capture_snapshot(
    migrated_database, db_connect
):
    async def exercise():
        async with db_connect(migrated_database) as connection:
            project, dataset, revision = uuid4(), uuid4(), uuid4()
            await connection.execute(
                sa.insert(Project).values(id=project, name="Synthetic")
            )
            await set_runtime_role(connection)
            await connection.execute(
                sa.insert(Dataset).values(
                    id=dataset, project_id=project, name="Fixture"
                )
            )
            await connection.execute(
                sa.insert(DatasetRevision).values(
                    id=revision,
                    project_id=project,
                    dataset_id=dataset,
                    version=1,
                    case_count=1,
                )
            )
            await connection.execute(
                sa.insert(DatasetCase).values(
                    project_id=project,
                    revision_id=revision,
                    position=1,
                    case_count=1,
                    provenance="capture",
                    source_trace_id=uuid4(),
                    source_span_id=uuid4(),
                )
            )
            with pytest.raises(DBAPIError) as denied:
                await connection.commit()
            assert denied.value.orig.sqlstate == "23514"

    asyncio.run(exercise())


async def listed(client, path, project, **params):
    response = await client.get(path, params=scope(project) | params)
    assert response.status_code == 200, response.text
    return response.json()


async def set_created_at(sessions, model, row_id, value):
    async with sessions.begin() as db:
        await db.execute(
            sa.update(model).where(model.id == UUID(row_id)).values(created_at=value)
        )


def test_dataset_list_pages_newest_first_inside_one_project(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as (
            client,
            sessions,
            projects,
            _,
        ):
            a, b, viewer = projects["a"], projects["b"], projects["viewer"]
            assert await listed(client, ROOT, a) == {
                "datasets": [],
                "next_cursor": None,
            }
            paths = [await new_dataset(client, a) for _ in range(3)]
            ids = [path.split("/")[-2] for path in paths]
            await new_dataset(client, b)
            # Two datasets share a timestamp, so the ID breaks the tie.
            base = datetime.now(UTC) - timedelta(hours=1)
            for dataset_id, minutes in zip(ids, (0, 1, 1), strict=True):
                await set_created_at(
                    sessions, Dataset, dataset_id, base + timedelta(minutes=minutes)
                )
            revisions = []
            for version in (7, 3):
                response = await publish(client, a, paths[0], version, SYNTHETIC)
                assert response.status_code == 201, response.text
                revisions.append(response.json()["revision_id"])

            full = await listed(client, ROOT, a)
            expected = [*sorted(ids[1:], reverse=True), ids[0]]
            assert [row["dataset_id"] for row in full["datasets"]] == expected
            assert full["next_cursor"] is None
            newest, oldest = full["datasets"][0], full["datasets"][-1]
            assert newest["latest_revision"] is None
            assert newest["created_at"] == utc_text(base + timedelta(minutes=1))
            assert set(newest) == {
                "dataset_id",
                "name",
                "created_at",
                "latest_revision",
            }
            # The latest revision is the last published, whatever its version.
            latest = oldest["latest_revision"]
            assert (latest["revision_id"], latest["version"]) == (revisions[1], 3)
            assert set(latest) == {"revision_id", "version", "created_at"}
            assert "fixture" not in str(full)

            seen, cursor = [], {}
            for _ in range(3):
                page = await listed(client, ROOT, a, limit=1, **cursor)
                seen += [row["dataset_id"] for row in page["datasets"]]
                cursor = {"cursor": page["next_cursor"]}
            assert seen == expected
            assert cursor == {"cursor": None}

            token = (await listed(client, ROOT, a, limit=1))["next_cursor"]
            tampered = token[:-2] + ("AA" if token[-2:] != "AA" else "BB")
            for project, params in (
                (a, {"cursor": tampered}),
                (b, {"cursor": token}),
                (a, {"cursor": ""}),
                (a, {"limit": "0"}),
                (a, {"limit": "101"}),
                (a, {"limit": "1.5"}),
                (a, {"order": "name"}),
                (a, {"limit": ["1", "2"]}),
            ):
                refused = await client.get(ROOT, params=scope(project) | params)
                assert refused.status_code == 400, params
                assert refused.json()["code"] == "malformed_json"
            doubled = await client.get(f"{ROOT}?project_id={a}&project_id={a}")
            assert doubled.status_code == 400

            assert (await listed(client, ROOT, viewer))["datasets"] == []
            for foreign in (projects["stranger"], uuid4()):
                refused = await client.get(ROOT, params=scope(foreign))
                assert (refused.status_code, refused.json()["code"]) == (
                    404,
                    "forbidden",
                )
            client.cookies.clear()
            assert (await client.get(ROOT, params=scope(a))).status_code == 401

    asyncio.run(exercise())


def test_dataset_list_hides_what_expiry_hides(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as (
            client,
            sessions,
            projects,
            _,
        ):
            project = projects["a"]
            expired, kept, empty = [
                await new_dataset(client, project) for _ in range(3)
            ]
            old = datetime.now(UTC) - timedelta(days=10)
            revisions = []
            for path in (expired, kept, kept):
                response = await publish(
                    client, project, path, len(revisions) + 1, SYNTHETIC
                )
                assert response.status_code == 201, response.text
                revisions.append(response.json()["revision_id"])
            for path in (expired, kept, empty):
                await set_created_at(sessions, Dataset, path.split("/")[-2], old)
            for revision_id in revisions[:2]:
                await set_created_at(sessions, DatasetRevision, revision_id, old)
            async with sessions.begin() as db:
                await db.execute(
                    sa.update(Project)
                    .where(Project.id == project)
                    .values(dataset_before=old + timedelta(days=1))
                )

            rows = (await listed(client, ROOT, project))["datasets"]
            assert [row["dataset_id"] for row in rows] == [kept.split("/")[-2]]
            assert rows[0]["latest_revision"]["revision_id"] == revisions[2]
            shown = (await listed(client, kept, project))["revisions"]
            assert [row["revision_id"] for row in shown] == [revisions[2]]
            # A dataset with no revisions left is as unknown as a foreign one.
            for path in (expired, empty):
                refused = await client.get(path, params=scope(project))
                assert (refused.status_code, refused.json()["code"]) == (
                    404,
                    "forbidden",
                )

    asyncio.run(exercise())


def test_revision_list_pages_newest_first_and_hides_foreign_datasets(
    migrated_database, auth_settings, peppers
):
    async def exercise():
        async with dashboard(migrated_database, auth_settings(), peppers) as (
            client,
            _sessions,
            projects,
            _,
        ):
            a, b, viewer = projects["a"], projects["b"], projects["viewer"]
            path = await new_dataset(client, a)
            other = await new_dataset(client, a)
            dataset_id = path.split("/")[-2]
            assert await listed(client, path, a) == {
                "dataset_id": dataset_id,
                "revisions": [],
                "next_cursor": None,
            }
            revisions = []
            for version in (5, 1, 9):
                response = await publish(client, a, path, version, SYNTHETIC)
                assert response.status_code == 201, response.text
                revisions.append(response.json()["revision_id"])

            full = await listed(client, path, a)
            assert [row["revision_id"] for row in full["revisions"]] == revisions[::-1]
            assert [row["version"] for row in full["revisions"]] == [9, 1, 5]
            assert full["next_cursor"] is None
            for row in full["revisions"]:
                assert set(row) == {
                    "revision_id",
                    "version",
                    "created_at",
                    "case_count",
                }
                assert row["case_count"] == 1
            assert "fixture" not in str(full)

            first = await listed(client, path, a, limit=2)
            rest = await listed(client, path, a, limit=2, cursor=first["next_cursor"])
            assert first["revisions"] + rest["revisions"] == full["revisions"]
            assert rest["next_cursor"] is None

            token = first["next_cursor"]
            tampered = token[:-2] + ("AA" if token[-2:] != "AA" else "BB")
            datasets_token = (await listed(client, ROOT, a, limit=1))["next_cursor"]
            for url, params in (
                (path, {"cursor": tampered}),
                (path, {"cursor": datasets_token}),
                (other, {"cursor": token}),
                (ROOT, {"cursor": token}),
                (path, {"limit": "101"}),
                (path, {"version": "1"}),
            ):
                refused = await client.get(url, params=scope(a) | params)
                assert refused.status_code == 400, params
                assert refused.json()["code"] == "malformed_json"

            for url, project in (
                (path, b),
                (path, viewer),
                (path, projects["stranger"]),
                (f"{ROOT}/{uuid4()}/revisions", a),
                (f"{ROOT}/not-a-uuid/revisions", a),
            ):
                refused = await client.get(url, params=scope(project))
                assert (refused.status_code, refused.json()["code"]) == (
                    404,
                    "forbidden",
                )
            client.cookies.clear()
            assert (await client.get(path, params=scope(a))).status_code == 401

    asyncio.run(exercise())
