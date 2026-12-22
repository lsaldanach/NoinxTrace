"""Capture encryption against PostgreSQL 16: ingestion, activation and rotation.

Every key and marker here is synthetic.
"""

import asyncio
import base64
import json
import logging
import runpy
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from app import datasets
from app.cli import main
from app.core.crypto import KEKS_ENV, MAX_KEY_USES, CryptoError, KeyRing, load_keyring
from app.core.ingest_keys import IngestKeyService
from app.dataset_validation import RevisionRequest
from app.db.models import (
    Dataset,
    DatasetCaptureContent,
    Project,
    ProjectKey,
    Span,
    SpanSearchText,
)
from app.db.session import create_session_factory
from app.encryption import (
    encrypt_project,
    encryption_status,
    read_capture,
    rewrap_keys,
    rotate_data_key,
)
from app.ingest import storage
from app.ingest.errors import IngestError
from app.ingest.search_text import SearchEncrypted, set_search_enabled
from app.ingest.storage import commit_batch, span_fingerprint
from app.ingest.validation import Batch
from app.main import create_app
from app.retention import sweep
from tests.db.test_recovery_db import Cluster, dump, execute, pg_tool, restore, run_tool

OLD_KEY = bytes(range(32))
NEW_KEY = bytes(range(100, 132))
OLD = KeyRing("old", {"old": OLD_KEY})
BOTH = KeyRing("new", {"new": NEW_KEY, "old": OLD_KEY})
NEW = KeyRing("new", {"new": NEW_KEY})
SERVER = Path(__file__).resolve().parents[2]
# The quote and the non-ASCII letter expose JSON-escaped copies.
MARKER = 'synthetic "captured" marker ñ7Qz'
AT = datetime.now(UTC) - timedelta(minutes=5)


def keks(ring):
    return " ".join(
        f"{key_id}:{base64.b64encode(key).decode()}"
        for key_id, key in ring.keys.items()
    )


def span(text=MARKER, *, span_id=None, trace_id=None):
    value = {"state": "captured", "value": [{"role": "user", "content": text}]}
    return {
        "trace_id": str(trace_id or uuid4()),
        "span_id": str(span_id or uuid4()),
        "parent_span_id": None,
        "started_at": AT.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "name": "Synthetic span",
        "kind": "model",
        "status": "success",
        "duration_ns": 4,
        "capture_policy_version": 1,
        "input": value,
        "output": value,
    }


@asynccontextmanager
async def database(url, *names, search=False):
    engine = create_async_engine(url, hide_parameters=True)
    sessions = create_session_factory(engine)
    ids = [uuid4() for _ in names]
    try:
        async with sessions.begin() as db:
            db.add_all(
                Project(id=project, name="Synthetic", search_text_enabled=search)
                for project in ids
            )
        yield (sessions, *ids)
    finally:
        await engine.dispose()


async def write(sessions, project, *spans, ring=OLD):
    return await commit_batch(
        sessions, project, Batch(str(uuid4()), list(spans)), keyring=ring
    )


async def stored(sessions, project):
    async with sessions() as db:
        rows = await db.scalars(
            sa.select(Span).where(Span.project_id == project).order_by(Span.span_id)
        )
        return list(rows)


async def read(sessions, project, span_id, column="input", ring=OLD):
    async with sessions() as db:
        return await read_capture(db, ring, project, UUID(str(span_id)), column)


async def count(sessions, table, project):
    async with sessions() as db:
        return await db.scalar(
            sa.select(sa.func.count())
            .select_from(table)
            .where(table.project_id == project)
        )


async def project_row(sessions, project):
    async with sessions() as db:
        return await db.get(Project, project)


def test_only_an_encrypted_project_seals_and_retains(migrated_database):
    async def scenario():
        async with database(migrated_database, "sealed", "plain") as context:
            sessions, sealed, plain = context
            assert await encrypt_project(sessions, OLD, sealed) == (0, True)
            item, other = span(), span()
            assert (await write(sessions, sealed, item))["accepted"] == 1
            assert (await write(sessions, plain, other, ring=None))["accepted"] == 1

            (row,) = await stored(sessions, sealed)
            assert row.input == row.output == {"state": "masked"}
            assert row.fingerprint_keyed
            assert row.ingest_fingerprint != span_fingerprint(item)
            assert MARKER.encode() not in row.input_sealed + row.output_sealed
            assert row.input_sealed != row.output_sealed
            assert await read(sessions, sealed, item["span_id"]) == item["input"]

            (row,) = await stored(sessions, plain)
            assert row.input == {"state": "masked"}
            assert row.input_sealed is row.input_key_id is None
            assert not row.fingerprint_keyed
            assert row.ingest_fingerprint == span_fingerprint(other)
            assert await read(sessions, plain, other["span_id"]) is None
            # Another project's span ID reads nothing.
            assert await read(sessions, plain, item["span_id"]) is None

            # A retry is a duplicate and changed content still conflicts.
            assert (await write(sessions, sealed, item))["duplicates"] == 1
            changed = span(
                "other text", span_id=item["span_id"], trace_id=item["trace_id"]
            )
            with pytest.raises(IngestError) as error:
                await write(sessions, sealed, changed)
            assert error.value.status == 409
            twice = span()
            with pytest.raises(IngestError) as error:
                await write(
                    sessions,
                    sealed,
                    twice,
                    span("x", span_id=twice["span_id"], trace_id=twice["trace_id"]),
                )
            assert error.value.status == 409

    asyncio.run(scenario())


def test_missing_or_wrong_operator_key_fails_closed(migrated_database, caplog):
    async def scenario():
        async with database(migrated_database, "sealed") as (sessions, project):
            await encrypt_project(sessions, OLD, project)
            item = span()
            await write(sessions, project, item)
            wrong = KeyRing("old", {"old": NEW_KEY})
            for ring in (None, wrong, NEW):
                with pytest.raises(IngestError) as error:
                    await write(sessions, project, span(), ring=ring)
                assert (error.value.status, error.value.code) == (
                    503,
                    "temporarily_unavailable",
                )
                with pytest.raises(CryptoError) as failure:
                    await read(sessions, project, item["span_id"], ring=ring)
                assert MARKER not in str(failure.value)
            assert len(await stored(sessions, project)) == 1

    caplog.set_level(logging.DEBUG)
    asyncio.run(scenario())
    assert "Ingestion refused" in caplog.text and MARKER not in caplog.text


def test_moved_or_altered_ciphertext_is_rejected(migrated_database):
    async def scenario():
        async with database(migrated_database, "a", "b") as (sessions, a, b):
            for project in (a, b):
                await encrypt_project(sessions, OLD, project)
            first, second = span("first"), span("second")
            foreign = span("third")
            await write(sessions, a, first, second)
            await write(sessions, b, foreign)
            rows = {row.span_id: row for row in await stored(sessions, a)}
            (outside,) = await stored(sessions, b)
            target = rows[UUID(first["span_id"])]
            original = (target.input_sealed, target.input_key_id)

            async def place(sealed):
                async with sessions.begin() as db:
                    await db.execute(
                        sa.update(Span)
                        .where(Span.project_id == a, Span.span_id == target.span_id)
                        .values(input_sealed=sealed)
                    )

            flipped = bytearray(original[0])
            flipped[-1] ^= 1
            for moved in (
                rows[UUID(second["span_id"])].input_sealed,  # another row
                target.output_sealed,  # another column
                outside.input_sealed,  # another project
                bytes(flipped),
                MARKER.encode(),  # plaintext posing as ciphertext
            ):
                await place(moved)
                with pytest.raises(CryptoError):
                    await read(sessions, a, first["span_id"])
            await place(original[0])
            assert await read(sessions, a, first["span_id"]) == first["input"]

            # The schema refuses a foreign key ID and plaintext beside ciphertext.
            for values in (
                {"input_key_id": outside.input_key_id},
                {"input": first["input"]},
                {"input_key_id": None},
            ):
                with pytest.raises(IntegrityError):
                    async with sessions.begin() as db:
                        await db.execute(
                            sa.update(Span).where(Span.project_id == a).values(**values)
                        )

    asyncio.run(scenario())


def test_activation_seals_existing_data_and_removes_copies(migrated_database):
    async def scenario():
        async with database(migrated_database, "home", search=True) as context:
            sessions, project = context
            spans = [span(), span(), span()]
            await write(sessions, project, *spans, ring=None)
            dataset_id = uuid4()
            capture = RevisionRequest.model_validate(
                {
                    "version": 1,
                    "cases": [
                        {
                            "provenance": "capture",
                            "source_trace_id": spans[0]["trace_id"],
                            "source_span_id": spans[0]["span_id"],
                        }
                    ],
                }
            )
            async with sessions.begin() as db:
                db.add(Dataset(id=dataset_id, project_id=project, name="Synthetic"))
                await db.flush()
                await datasets.create_revision(db, project, dataset_id, capture)
            assert await count(sessions, SpanSearchText, project) == 6
            assert await count(sessions, DatasetCaptureContent, project) == 1
            # A row from before the metadata-only policy still holds its value.
            async with sessions.begin() as db:
                await db.execute(
                    sa.update(Span)
                    .where(
                        Span.project_id == project,
                        Span.span_id == UUID(spans[1]["span_id"]),
                    )
                    .values(input=spans[1]["input"])
                )

            # One batch for the captured case, six for the search rows.
            done = await encrypt_project(
                sessions, OLD, project, batch_size=1, batches=8
            )
            assert done == (1, False)
            state = await project_row(sessions, project)
            assert state.encryption_state == "activating"
            assert not state.search_text_enabled
            assert await count(sessions, SpanSearchText, project) == 0
            assert await count(sessions, DatasetCaptureContent, project) == 0
            # Ingestion is already sealed while activation is unfinished.
            during = span()
            await write(sessions, project, during)
            assert await read(sessions, project, during["span_id"]) == during["input"]
            # Retries work for converted and unconverted rows alike.
            assert (await write(sessions, project, *spans))["duplicates"] == 3
            with pytest.raises(ValueError):
                await rotate_data_key(sessions, OLD, project)
            with pytest.raises(SearchEncrypted):
                await set_search_enabled(sessions, project, True)
            with pytest.raises(IntegrityError):
                async with sessions.begin() as db:
                    await db.execute(
                        sa.update(Project)
                        .where(Project.id == project)
                        .values(search_text_enabled=True)
                    )

            with pytest.raises(CryptoError):
                await encrypt_project(sessions, NEW, project)
            total, active = await encrypt_project(sessions, OLD, project, batch_size=2)
            assert active and total >= 2
            assert (await project_row(sessions, project)).encryption_state == "active"
            rows = await stored(sessions, project)
            assert all(row.fingerprint_keyed for row in rows)
            assert all(row.input.keys() == {"state"} for row in rows)
            assert (
                await read(sessions, project, spans[1]["span_id"]) == spans[1]["input"]
            )
            assert (await write(sessions, project, *spans))["duplicates"] == 3
            assert await encrypt_project(sessions, OLD, project) == (0, True)
            assert await count(sessions, ProjectKey, project) == 2

            # A captured dataset case can no longer be made.
            with pytest.raises(datasets.SourceUnavailable):
                async with sessions.begin() as db:
                    await datasets.create_revision(
                        db,
                        project,
                        dataset_id,
                        capture.model_copy(update={"version": 2}),
                    )

    asyncio.run(scenario())


def test_interrupted_deletion_of_copies_resumes(migrated_database):
    async def scenario():
        async with database(migrated_database, "home", search=True) as context:
            sessions, project = context
            spans = [span(), span(), span()]
            await write(sessions, project, *spans, ring=None)

            assert await encrypt_project(
                sessions, OLD, project, batch_size=2, batches=1
            ) == (0, False)
            state = await project_row(sessions, project)
            assert state.encryption_state == "activating"
            assert not state.search_text_enabled
            assert await count(sessions, SpanSearchText, project) == 4
            # A write in the meantime adds no copy.
            await write(sessions, project, span())
            assert await count(sessions, SpanSearchText, project) == 4

            assert await encrypt_project(
                sessions, OLD, project, batch_size=2, batches=2
            ) == (0, False)
            assert await count(sessions, SpanSearchText, project) == 0
            assert (await project_row(sessions, project)).encryption_state != "active"
            assert (await encrypt_project(sessions, OLD, project))[1]

    asyncio.run(scenario())


def test_second_run_seals_what_an_older_version_wrote(migrated_database, monkeypatch):
    async def scenario():
        async with database(migrated_database, "home") as (sessions, project):
            await encrypt_project(sessions, OLD, project)

            async def without_keys(db, project_id):
                return None

            item = span()
            with monkeypatch.context() as old_version:
                old_version.setattr(storage, "_lock_project", without_keys)
                await write(sessions, project, item, ring=None)
            (status,) = {row[-1] for row in await encryption_status(sessions)}
            assert status == 1

            assert await encrypt_project(sessions, OLD, project) == (1, True)
            assert {row[-1] for row in await encryption_status(sessions)} == {0}
            (row,) = await stored(sessions, project)
            assert row.fingerprint_keyed
            assert (await write(sessions, project, item))["duplicates"] == 1

    asyncio.run(scenario())


def test_runtime_role_cannot_lower_the_use_count(
    migrated_database, monkeypatch, alembic_config, test_server_url
):
    with Cluster(test_server_url) as cluster:
        url = cluster.create()
        cluster.migrate(url, monkeypatch, alembic_config)

        async def scenario():
            async with database(url, "home") as (sessions, project):
                await encrypt_project(sessions, OLD, project)
            update = (
                f"UPDATE project_keys SET uses = {{}} WHERE project_id = '{project}'"
            )
            runtime = cluster.as_runtime(url)
            await execute(runtime, update.format("uses + 5"))
            with pytest.raises(DBAPIError, match="cannot decrease"):
                await execute(runtime, update.format("0"))
            with pytest.raises(DBAPIError, match="permission denied"):
                await execute(runtime, "DELETE FROM project_keys")

        asyncio.run(scenario())


def test_activation_concurrent_with_ingestion(migrated_database):
    async def scenario():
        async with database(migrated_database, "home", search=True) as context:
            sessions, project = context
            before = [span() for _ in range(20)]
            await write(sessions, project, *before, ring=None)
            late = [span() for _ in range(20)]

            async def ingest():
                for item in late:
                    await write(sessions, project, item)

            (_, done), _ = await asyncio.gather(
                encrypt_project(sessions, OLD, project, batch_size=3), ingest()
            )
            assert done
            assert await count(sessions, SpanSearchText, project) == 0
            rows = await stored(sessions, project)
            assert len(rows) == 40 and all(row.fingerprint_keyed for row in rows)
            for item in late:
                got = await read(sessions, project, item["span_id"])
                # A span committed before activation started kept no value.
                assert got in (None, item["input"])

    asyncio.run(scenario())


def test_interrupted_rotation_of_both_keys(migrated_database, monkeypatch):
    async def scenario():
        async with database(migrated_database, "a", "b") as (sessions, a, b):
            for project in (a, b):
                await encrypt_project(sessions, OLD, project)
            spans = [span(f"text {number}") for number in range(5)]
            await write(sessions, a, *spans)
            old_key = (await project_row(sessions, a)).encryption_key_id

            async def all_readable(ring):
                for item in spans:
                    got = await read(sessions, a, item["span_id"], ring=ring)
                    assert got == item["input"]

            assert await rotate_data_key(sessions, OLD, a, batch_size=2, batches=1) == (
                2,
                False,
            )
            new_key = (await project_row(sessions, a)).encryption_key_id
            assert new_key != old_key
            keys = {row.input_key_id for row in await stored(sessions, a)}
            assert keys == {old_key, new_key}
            await all_readable(OLD)
            late = span("late")
            await write(sessions, a, late)
            spans.append(late)
            # The old key cannot be removed while a value uses it.
            with pytest.raises(IntegrityError):
                async with sessions.begin() as db:
                    await db.execute(
                        sa.delete(ProjectKey).where(
                            ProjectKey.project_id == a, ProjectKey.id == old_key
                        )
                    )
            assert await rotate_data_key(sessions, OLD, a, batch_size=2) == (3, True)
            assert (await project_row(sessions, a)).encryption_key_id == new_key
            assert await count(sessions, ProjectKey, a) == 2
            await all_readable(OLD)

            sealed = [row.input_sealed for row in await stored(sessions, a)]
            wrap = KeyRing.wrap
            seen = []

            def interrupted(ring, project_id, *arguments):
                if seen and project_id != seen[0]:
                    raise RuntimeError("interrupted")
                seen.append(project_id)
                return wrap(ring, project_id, *arguments)

            monkeypatch.setattr(KeyRing, "wrap", interrupted)
            with pytest.raises(RuntimeError):
                await rewrap_keys(sessions, BOTH)
            monkeypatch.setattr(KeyRing, "wrap", wrap)
            used = {row[2] for row in await encryption_status(sessions)}
            assert used == {"old", "new"}
            await all_readable(BOTH)
            for project in (a, b):
                await write(sessions, project, span(), ring=BOTH)
            assert await rewrap_keys(sessions, BOTH) == 2
            assert await rewrap_keys(sessions, BOTH) == 0
            used = {row[2] for row in await encryption_status(sessions)}
            assert used == {"new"}
            await all_readable(NEW)
            with pytest.raises(CryptoError):
                await read(sessions, a, spans[0]["span_id"], ring=OLD)
            after = [row.input_sealed for row in await stored(sessions, a)]
            assert set(sealed) <= set(after)

    asyncio.run(scenario())


def test_use_limit_and_retention(migrated_database):
    async def scenario():
        async with database(migrated_database, "home") as (sessions, project):
            await encrypt_project(sessions, OLD, project)
            item = span()
            await write(sessions, project, item)
            key_id = (await project_row(sessions, project)).encryption_key_id
            async with sessions.begin() as db:
                key = await db.get(ProjectKey, (project, key_id))
                assert key.uses == 2
                key.uses = MAX_KEY_USES - 1
            with pytest.raises(IngestError) as error:
                await write(sessions, project, span())
            assert error.value.status == 503
            assert len(await stored(sessions, project)) == 1

            async with sessions.begin() as db:
                while await sweep(db, project, "traces", days=1, limit=100):
                    pass
            async with sessions.begin() as db:
                await db.execute(
                    sa.text(
                        "UPDATE projects SET ingest_before = clock_timestamp() "
                        "WHERE id = :id"
                    ),
                    {"id": project},
                )
                while await sweep(db, project, "traces", days=1, limit=100):
                    pass
            assert await stored(sessions, project) == []

    asyncio.run(scenario())


def test_migration_round_trip_and_refusal(migrated_database, alembic_config):
    command.downgrade(alembic_config, "0013_judge")
    command.upgrade(alembic_config, "head")

    async def activate():
        async with database(migrated_database, "home") as (sessions, project):
            await encrypt_project(sessions, OLD, project)

    asyncio.run(activate())
    with pytest.raises(RuntimeError, match="refused"):
        command.downgrade(alembic_config, "0013_judge")
    command.upgrade(alembic_config, "head")


def test_cli_prints_no_key_or_content(migrated_database, monkeypatch, capsys):
    async def arrange():
        async with database(migrated_database, "home", search=True) as context:
            sessions, project = context
            await write(sessions, project, span(), ring=None)
            return str(project)

    project = asyncio.run(arrange())
    target = ["--project-id", project, "--apply"]
    assert main(["encrypt-project", *target, "--delete-derived-copies"]) == 1
    monkeypatch.setenv(KEKS_ENV, keks(OLD))
    capsys.readouterr()

    async def untouched():
        async with database(migrated_database) as (sessions,):
            assert (await project_row(sessions, UUID(project))).encryption_state is None
            assert await count(sessions, SpanSearchText, UUID(project)) == 2
            assert await count(sessions, ProjectKey, UUID(project)) == 0

    # The first start needs its own confirmation and says what it would delete.
    assert main(["encrypt-project", *target]) == 1
    refused = capsys.readouterr().err
    assert "Nothing changed" in refused and "2 search text rows" in refused
    assert "cannot be turned off" in refused and "retained" in refused
    assert "evaluation outputs" in refused
    asyncio.run(untouched())
    first = [*target, "--delete-derived-copies", "--batches", "1", "--batch-size", "1"]
    assert main(["encrypt-project", *first]) == 0
    started = capsys.readouterr().out
    assert started.index("permanently deletes") < started.index("Rewrote")
    # Resuming needs no confirmation.
    assert main(["encrypt-project", *target]) == 0
    assert main(["rotate-data-key", *target]) == 0
    monkeypatch.setenv(KEKS_ENV, keks(BOTH))
    assert load_keyring().current == "new"
    assert main(["rewrap-keys", "--apply"]) == 0
    assert main(["encryption-status"]) == 0
    assert main(["set-search", "--project-id", project, "--enable"]) == 1
    output = capsys.readouterr()
    text = output.out + output.err
    assert "Encryption active" in text and "operator_key=new" in text
    assert "text search is not available" in text
    for key in (OLD_KEY, NEW_KEY):
        assert base64.b64encode(key).decode() not in text and key.hex() not in text
    assert MARKER not in text


def encodings(text):
    """Byte forms under which a copy of the text could appear in a dump or log."""
    raw = text.encode("utf-8")
    ascii_json = text.encode("unicode_escape")
    forms = {raw, ascii_json, raw.hex().encode()}
    for escaped in (
        json.dumps(text)[1:-1],
        json.dumps(text, ensure_ascii=False)[1:-1],
    ):
        once = escaped.encode("utf-8")
        # COPY text format doubles backslashes.
        forms |= {once, once.replace(b"\\", b"\\\\"), once.hex().encode()}
    for offset in range(3):
        chunk = raw[offset:]
        forms.add(base64.b64encode(chunk[: len(chunk) // 3 * 3]))
    return forms


def grant_runtime(cluster, url):
    """The grants of container-migrate.py, reapplied to a restored copy."""
    grants = runpy.run_path(str(SERVER / "container-migrate.py"))["GRANTS"]
    asyncio.run(
        execute(
            cluster.as_owner(url),
            *(g.replace("noinxtrace_runtime", cluster.runtime) for g in grants),
        )
    )


def test_dump_restore_and_logs_hold_no_plaintext(
    test_server_url,
    alembic_config,
    auth_settings,
    peppers,
    monkeypatch,
    tmp_path,
    caplog,
):
    """pg_dump of an encrypted project, a restored copy and everything logged."""
    pg_tool("pg_dump")
    monkeypatch.setenv(KEKS_ENV, keks(OLD))
    caplog.set_level(logging.DEBUG)
    sent: list[str] = []
    items = [span(), span()]
    project = uuid4()

    async def fill(cluster, url):
        owner = create_async_engine(cluster.as_owner(url), hide_parameters=True)
        runtime = create_async_engine(cluster.as_runtime(url), hide_parameters=True)

        @sa.event.listens_for(runtime.sync_engine, "before_cursor_execute")
        def record(conn, cursor, statement, parameters, context, executemany):
            sent.append(f"{statement} {parameters!r}")

        try:
            sessions = create_session_factory(owner)
            async with sessions.begin() as db:
                db.add(Project(id=project, name="Synthetic"))
                await db.flush()
                issued = await IngestKeyService(peppers).create(db, project)
            await encrypt_project(sessions, OLD, project)
            app = create_app(
                settings=auth_settings(),
                peppers=peppers,
                session_factory=create_session_factory(runtime),
            )
            batch = {"schema_version": 1, "batch_id": str(uuid4()), "spans": items}
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="https://dashboard.test"
            ) as client:
                headers = {"Authorization": f"Bearer {issued.key}"}
                first = await client.post("/v1/ingest", json=batch, headers=headers)
                assert first.status_code == 200, first.text
                again = await client.post("/v1/ingest", json=batch, headers=headers)
                assert again.json()["duplicates"] == 2
                batch["spans"] = [items[0] | {"name": "Changed"}]
                conflict = await client.post("/v1/ingest", json=batch, headers=headers)
                assert conflict.status_code == 409
                assert MARKER not in first.text + again.text + conflict.text
            # The runtime role reads wrapped keys and can change only the count.
            for statement in (
                "UPDATE project_keys SET wrapped = wrapped",
                "UPDATE project_keys SET kek_id = 'x'",
                "DELETE FROM project_keys",
                "INSERT INTO project_keys SELECT * FROM project_keys",
                "UPDATE projects SET encryption_state = NULL",
            ):
                with pytest.raises(DBAPIError):
                    async with runtime.begin() as connection:
                        await connection.exec_driver_sql(statement)
        finally:
            await owner.dispose()
            await runtime.dispose()

    async def reads(cluster, url, ring):
        engine = create_async_engine(cluster.as_owner(url), hide_parameters=True)
        try:
            sessions = create_session_factory(engine)
            return await read(sessions, project, items[0]["span_id"], ring=ring)
        finally:
            await engine.dispose()

    with Cluster(test_server_url) as cluster:
        source = cluster.create()
        cluster.migrate(source, monkeypatch, alembic_config)
        asyncio.run(fill(cluster, source))
        archive, plain = tmp_path / "backup.dump", tmp_path / "backup.sql"
        dump(source, archive)
        run_tool(
            source,
            "pg_dump",
            f"--dbname={source.database}",
            "--inserts",
            f"--file={plain}",
        )
        dumped = plain.read_bytes()
        assert b"project_keys" in dumped and str(project).encode() in dumped

        target = cluster.create()
        restore(target, archive, cluster.owner)
        grant_runtime(cluster, target)
        assert asyncio.run(reads(cluster, target, OLD)) == items[0]["input"]
        for ring in (None, NEW, KeyRing("old", {"old": NEW_KEY})):
            with pytest.raises(CryptoError) as error:
                asyncio.run(reads(cluster, target, ring))
            assert MARKER not in str(error.value)

    logged = (caplog.text + "\n".join(sent)).encode("utf-8", "backslashreplace")
    assert sent
    for form in encodings(MARKER) | {OLD_KEY.hex().encode(), base64.b64encode(OLD_KEY)}:
        assert form not in dumped
        assert form not in logged


def test_the_marker_scan_detects_a_planted_copy():
    planted = base64.b64encode(f"x{MARKER}".encode())
    assert any(form in planted for form in encodings(MARKER))
    assert (
        json.dumps({"v": MARKER}).encode().find(json.dumps(MARKER)[1:-1].encode()) > 0
    )
