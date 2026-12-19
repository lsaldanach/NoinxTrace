"""Ingest key lifecycle against a disposable PostgreSQL database."""

import asyncio
import hmac
import logging
import secrets
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.core import ingest_keys
from app.core.ingest_keys import (
    IngestKeyNotFound,
    IngestKeyService,
    IngestKeyStateError,
    InvalidIngestKey,
    Peppers,
    format_key,
    hash_secret,
    parse_key,
)
from app.db.models import IngestKey, Project
from app.db.session import create_database_engine, create_session_factory

# Synthetic values for tests only.
PEPPER = "k7Qz3vLm9XtR2bWn5HcY8dFg1JsP4aEu6oVi0TyZ"
NEXT_PEPPER = "B2nW8eRt5YuI1oPa7SdF3gHj9KlZ4xCv6QmN0bTy"
START = datetime(2030, 1, 1, 12, 0, tzinfo=timezone.utc)  # noqa: UP017


class Clock:
    def __init__(self):
        self.now = START

    def __call__(self):
        return self.now

    def advance(self, **delta):
        self.now += timedelta(**delta)


@dataclass
class Env:
    factory: object
    clock: Clock
    service: IngestKeyService
    events: list = field(default_factory=list)


@asynccontextmanager
async def environment(**service_options):
    engine = create_database_engine()
    clock = Clock()
    events = []
    service = IngestKeyService(
        service_options.pop("peppers", Peppers(1, {1: PEPPER})),
        clock=clock,
        audit=events.append,
        **service_options,
    )
    try:
        yield Env(create_session_factory(engine), clock, service, events)
    finally:
        await engine.dispose()


async def run(env, call, *args, **kwargs):
    """Run one service call as a request would: commit on success, else roll back."""
    async with env.factory() as session:
        result = await call(session, *args, **kwargs)
        await session.commit()
        return result


@asynccontextmanager
async def blocked_by(holder, waiter, operation):
    holder_pid = await holder.scalar(sa.text("SELECT pg_backend_pid()"))
    waiter_pid = await waiter.scalar(sa.text("SELECT pg_backend_pid()"))
    task = asyncio.create_task(operation())

    async def wait_for_lock_wait():
        while not task.done():
            blockers = await holder.scalar(
                sa.text("SELECT pg_blocking_pids(:pid)"), {"pid": waiter_pid}
            )
            if holder_pid in blockers:
                return
            await asyncio.sleep(0.01)
        pytest.fail("Expected the operation to wait for the row lock")

    try:
        await asyncio.wait_for(wait_for_lock_wait(), timeout=5)
        yield task
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def new_project(env):
    project_id = uuid4()
    async with env.factory() as session:
        await session.execute(
            sa.insert(Project).values(id=project_id, name="Synthetic project")
        )
        await session.commit()
    return project_id


async def rejection(env, key, **kwargs):
    with pytest.raises(InvalidIngestKey) as rejected:
        await run(env, env.service.verify, key, **kwargs)
    return rejected.value


async def database_text(env):
    async with env.factory() as session:
        names = await session.scalars(
            sa.text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        )
        parts = []
        for name in names.all():
            rows = await session.scalars(sa.text(f'SELECT t::text FROM "{name}" AS t'))
            parts.extend(rows)
    return "\n".join(parts)


def secrets_of(*keys):
    forbidden = {PEPPER, NEXT_PEPPER, PEPPER.encode().hex(), NEXT_PEPPER.encode().hex()}
    for key in keys:
        parsed = parse_key(key)
        forbidden |= {
            key,
            parsed.secret,
            parsed.secret.encode().hex(),
            bytes.fromhex(parsed.secret).hex(),
        }
    return forbidden


def assert_clean(text, forbidden):
    for value in forbidden:
        assert value not in text


def test_issue_stores_only_public_id_and_keyed_digest(migrated_database):
    async def exercise():
        async with environment() as env:
            project = await new_project(env)
            env.clock.advance(minutes=1)
            issued = await run(env, env.service.create, project)
            parsed = parse_key(issued.key)
            assert parsed is not None
            assert issued.info.public_id == parsed.public_id
            assert issued.info.project_id == project

            async with env.factory() as session:
                row = (await session.execute(sa.select(IngestKey))).scalars().one()
            assert row.public_id == parsed.public_id
            assert row.project_id == project
            assert row.digest == hash_secret(PEPPER, parsed.public_id, parsed.secret)
            assert len(row.digest) == 32
            assert row.pepper_version == 1
            assert row.created_at == env.clock.now
            assert row.expires_at is None
            assert row.last_used_at is None
            assert row.revoked_at is None
            assert row.rotated_at is None
            assert_clean(await database_text(env), secrets_of(issued.key))

    asyncio.run(exercise())


def test_secret_is_shown_once(migrated_database):
    async def exercise():
        async with environment() as env:
            project = await new_project(env)
            issued = await run(env, env.service.create, project)
            verified = await run(env, env.service.verify, issued.key)
            listed = await run(env, env.service.list_keys, project)
            revoked = await run(env, env.service.revoke, project, issued.info.public_id)
            forbidden = secrets_of(issued.key)
            for value in (verified, listed, revoked, issued.info):
                assert not hasattr(value, "key")
                assert_clean(repr(value), forbidden)
            assert_clean(repr(issued), forbidden)
            assert [info.public_id for info in listed] == [issued.info.public_id]

    asyncio.run(exercise())


def test_verify_returns_the_project(migrated_database):
    async def exercise():
        async with environment() as env:
            project = await new_project(env)
            issued = await run(env, env.service.create, project)
            result = await run(env, env.service.verify, issued.key, project_id=project)
            assert result.project_id == project
            assert result.public_id == issued.info.public_id

    asyncio.run(exercise())


def test_unknown_id_and_wrong_secret_are_indistinguishable(migrated_database):
    async def exercise():
        async with environment() as env:
            project = await new_project(env)
            issued = await run(env, env.service.create, project)
            parsed = parse_key(issued.key)
            wrong_secret = format_key(parsed.public_id, secrets.token_hex(32))
            unknown_id = format_key(secrets.token_hex(16), parsed.secret)
            malformed = "nxt_not-a-key"
            errors = [
                await rejection(env, value)
                for value in (wrong_secret, unknown_id, malformed, None, 7)
            ]
            assert {type(error) for error in errors} == {InvalidIngestKey}
            assert len({(str(error), error.args) for error in errors}) == 1
            for error in errors:
                assert_clean(str(error) + repr(error), secrets_of(issued.key))

    asyncio.run(exercise())


def test_digests_are_compared_in_constant_time(migrated_database, monkeypatch):
    calls = []

    def spy(first, second):
        calls.append((len(first), len(second)))
        return hmac.compare_digest(first, second)

    async def exercise():
        async with environment() as env:
            project = await new_project(env)
            issued = await run(env, env.service.create, project)
            parsed = parse_key(issued.key)
            monkeypatch.setattr(
                ingest_keys,
                "hmac",
                SimpleNamespace(compare_digest=spy, new=hmac.new),
            )
            await run(env, env.service.verify, issued.key)
            assert calls == [(32, 32)]
            calls.clear()
            # An unknown id, a malformed key and a wrong secret all compare once.
            await rejection(env, format_key(secrets.token_hex(16), parsed.secret))
            await rejection(env, "nxt_malformed")
            await rejection(env, format_key(parsed.public_id, secrets.token_hex(32)))
            assert calls == [(32, 32)] * 3

    asyncio.run(exercise())


def test_expired_key_authenticates_nothing(migrated_database):
    async def exercise():
        async with environment() as env:
            project = await new_project(env)
            expires_at = env.clock.now + timedelta(hours=1)
            issued = await run(env, env.service.create, project, expires_at=expires_at)
            assert issued.info.expires_at == expires_at
            env.clock.advance(minutes=59, seconds=59)
            await run(env, env.service.verify, issued.key)
            env.clock.advance(seconds=1)
            await rejection(env, issued.key)
            env.clock.advance(days=1)
            await rejection(env, issued.key)

            for bad in (env.clock.now, env.clock.now - timedelta(seconds=1)):
                with pytest.raises(ValueError):
                    await run(env, env.service.create, project, expires_at=bad)
            with pytest.raises(ValueError):
                naive = (env.clock.now + timedelta(days=1)).replace(tzinfo=None)
                await run(env, env.service.create, project, expires_at=naive)

    asyncio.run(exercise())


def test_revocation_applies_to_the_next_request(migrated_database):
    async def exercise():
        async with environment() as env:
            project = await new_project(env)
            issued = await run(env, env.service.create, project)
            async with env.factory() as stale:
                await env.service.verify(stale, issued.key)
                await stale.commit()
                env.clock.advance(seconds=30)
                info = await run(
                    env, env.service.revoke, project, issued.info.public_id
                )
                assert info.revoked_at == env.clock.now
                # The same open session sees the revocation, not a cached row.
                with pytest.raises(InvalidIngestKey):
                    await env.service.verify(stale, issued.key)
            await rejection(env, issued.key)

            env.clock.advance(hours=1)
            again = await run(env, env.service.revoke, project, issued.info.public_id)
            assert again.revoked_at == info.revoked_at
            assert [event.action for event in env.events] == ["issued", "revoked"]

    asyncio.run(exercise())


def test_verify_rejects_revocation_committed_while_waiting_for_lock(migrated_database):
    async def exercise():
        async with environment() as env:
            project = await new_project(env)
            issued = await run(env, env.service.create, project)

            async with env.factory() as revoker, env.factory() as verifier:
                await env.service.revoke(revoker, project, issued.info.public_id)
                async with blocked_by(
                    revoker, verifier, lambda: env.service.verify(verifier, issued.key)
                ) as verification:
                    await revoker.commit()
                    with pytest.raises(InvalidIngestKey):
                        await asyncio.wait_for(verification, timeout=5)

            (info,) = await run(env, env.service.list_keys, project)
            assert info.revoked_at == env.clock.now
            assert info.last_used_at is None

    asyncio.run(exercise())


@pytest.mark.parametrize("change", ["revoked", "expired", "touched"])
def test_usage_update_rechecks_key_state_under_lock(
    migrated_database, monkeypatch, change
):
    async def exercise():
        async with environment() as env:
            project = await new_project(env)
            issued = await run(env, env.service.create, project)
            public_id = issued.info.public_id
            concurrent_use = env.clock.now
            load = env.service._load

            async with env.factory() as verifier:

                async def load_with_interleaving(
                    session, public_id, *, project_id, lock
                ):
                    row = await load(
                        session, public_id, project_id=project_id, lock=lock
                    )
                    if session is verifier and not lock:
                        # Commit a change in a second session after the initial read.
                        if change == "revoked":
                            await run(env, env.service.revoke, project, public_id)
                        elif change == "expired":
                            await run(
                                env,
                                env.service.rotate,
                                project,
                                public_id,
                                overlap=timedelta(0),
                            )
                        else:
                            await run(env, env.service.verify, issued.key)
                            env.clock.advance(seconds=1)
                    return row

                monkeypatch.setattr(env.service, "_load", load_with_interleaving)
                if change == "touched":
                    verified = await env.service.verify(verifier, issued.key)
                    assert verified.project_id == project
                    await verifier.commit()
                else:
                    with pytest.raises(InvalidIngestKey):
                        await env.service.verify(verifier, issued.key)
                    await verifier.rollback()

            keys = await run(env, env.service.list_keys, project)
            predecessor = next(key for key in keys if key.public_id == public_id)
            expected = concurrent_use if change == "touched" else None
            assert predecessor.last_used_at == expected

    asyncio.run(exercise())


def test_lifecycle_logs_and_events_are_pre_commit_intents(migrated_database, caplog):
    async def exercise():
        async with environment() as env:
            project = await new_project(env)
            async with env.factory() as session:
                first = await env.service.create(session, project)
                second = await env.service.rotate(
                    session, project, first.info.public_id
                )
                await env.service.revoke(session, project, second.info.public_id)
                actions = ["issued", "rotated", "revoked"]
                assert [event.action for event in env.events] == actions
                assert all(event.project_id == project for event in env.events)
                messages = [
                    record.getMessage()
                    for record in caplog.records
                    if record.name == ingest_keys.logger.name
                ]
                assert messages == [
                    f"ingest key {action} phase=pre_commit key={event.key_prefix}"
                    for action, event in zip(actions, env.events, strict=True)
                ]
                await session.rollback()
            assert await run(env, env.service.list_keys, project) == []

    with caplog.at_level(logging.INFO, logger=ingest_keys.logger.name):
        asyncio.run(exercise())


def test_revoke_and_rotate_are_scoped_to_the_project(migrated_database):
    async def exercise():
        async with environment() as env:
            project_a = await new_project(env)
            project_b = await new_project(env)
            key_a = await run(env, env.service.create, project_a)
            key_b = await run(env, env.service.create, project_b)

            for call in (env.service.revoke, env.service.rotate):
                with pytest.raises(IngestKeyNotFound):
                    await run(env, call, project_b, key_a.info.public_id)
            for value in ("0" * 32, "not-an-id", "' OR 1=1 --"):
                with pytest.raises(IngestKeyNotFound):
                    await run(env, env.service.revoke, project_a, value)

            assert await run(env, env.service.list_keys, project_b) == [key_b.info]
            assert await run(env, env.service.list_keys, project_a) == [key_a.info]
            await rejection(env, key_a.key, project_id=project_b)
            await rejection(env, key_b.key, project_id=project_a)
            await run(env, env.service.verify, key_a.key, project_id=project_a)
            # The foreign attempts changed nothing for either project.
            await run(env, env.service.verify, key_a.key)
            await run(env, env.service.verify, key_b.key)

    asyncio.run(exercise())


def test_create_requires_an_existing_project(migrated_database):
    async def exercise():
        async with environment() as env:
            with pytest.raises(IntegrityError):
                await run(env, env.service.create, uuid4())
            async with env.factory() as session:
                count = await session.scalar(
                    sa.select(sa.func.count()).select_from(IngestKey)
                )
            assert count == 0

    asyncio.run(exercise())


def test_rotation_keeps_the_predecessor_for_the_overlap_window(migrated_database):
    async def exercise():
        async with environment() as env:
            project = await new_project(env)
            first = await run(env, env.service.create, project)
            env.clock.advance(hours=1)
            second = await run(
                env,
                env.service.rotate,
                project,
                first.info.public_id,
                overlap=timedelta(minutes=10),
            )
            assert second.info.project_id == project
            assert second.info.public_id != first.info.public_id
            assert second.key != first.key

            cutoff = env.clock.now + timedelta(minutes=10)
            listed = {
                info.public_id: info
                for info in await run(env, env.service.list_keys, project)
            }
            assert listed[first.info.public_id].rotated_at == env.clock.now
            assert listed[first.info.public_id].expires_at == cutoff
            assert listed[second.info.public_id].expires_at is None

            env.clock.advance(minutes=9, seconds=59)
            await run(env, env.service.verify, first.key)
            await run(env, env.service.verify, second.key)
            env.clock.advance(seconds=1)
            await rejection(env, first.key)
            await run(env, env.service.verify, second.key)

            assert [event.action for event in env.events] == [
                "issued",
                "rotated",
            ]
            assert env.events[1].successor_prefix == second.info.public_id[:8]

    asyncio.run(exercise())


def test_rotation_options_and_refusals(migrated_database):
    async def exercise():
        async with environment(rotation_overlap=timedelta(minutes=5)) as env:
            project = await new_project(env)

            default = await run(env, env.service.create, project)
            await run(env, env.service.rotate, project, default.info.public_id)
            env.clock.advance(minutes=5)
            await rejection(env, default.key)

            # A zero overlap retires the predecessor at once.
            immediate = await run(env, env.service.create, project)
            await run(
                env,
                env.service.rotate,
                project,
                immediate.info.public_id,
                overlap=timedelta(0),
            )
            await rejection(env, immediate.key)

            # The overlap is bounded, and never extends an earlier expiry.
            soon = await run(
                env,
                env.service.create,
                project,
                expires_at=env.clock.now + timedelta(minutes=1),
            )
            for overlap in (timedelta(days=31), timedelta(seconds=-1)):
                with pytest.raises(ValueError):
                    await run(
                        env,
                        env.service.rotate,
                        project,
                        soon.info.public_id,
                        overlap=overlap,
                    )
            await run(
                env,
                env.service.rotate,
                project,
                soon.info.public_id,
                overlap=timedelta(days=30),
            )
            env.clock.advance(minutes=1)
            await rejection(env, soon.key)

            # A key rotates once, and a revoked or expired key does not rotate.
            twice = await run(env, env.service.create, project)
            await run(env, env.service.rotate, project, twice.info.public_id)
            with pytest.raises(IngestKeyStateError):
                await run(env, env.service.rotate, project, twice.info.public_id)
            revoked = await run(env, env.service.create, project)
            await run(env, env.service.revoke, project, revoked.info.public_id)
            with pytest.raises(IngestKeyStateError):
                await run(env, env.service.rotate, project, revoked.info.public_id)
            expired = await run(
                env,
                env.service.create,
                project,
                expires_at=env.clock.now + timedelta(hours=1),
            )
            env.clock.advance(hours=2)
            with pytest.raises(IngestKeyStateError):
                await run(env, env.service.rotate, project, expired.info.public_id)

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("expiring_key", "error"),
    [("predecessor", IngestKeyStateError), ("successor", ValueError)],
)
def test_rotate_rejects_expiry_during_lock_wait(migrated_database, expiring_key, error):
    async def exercise():
        async with environment() as env:
            project = await new_project(env)
            expires_at = env.clock.now + timedelta(seconds=1)
            issued = await run(
                env,
                env.service.create,
                project,
                expires_at=expires_at if expiring_key == "predecessor" else None,
            )
            public_id = issued.info.public_id

            async with env.factory() as holder, env.factory() as rotator:
                await holder.scalar(
                    sa.select(IngestKey.public_id)
                    .where(IngestKey.public_id == public_id)
                    .with_for_update()
                )
                async with blocked_by(
                    holder,
                    rotator,
                    lambda: env.service.rotate(
                        rotator,
                        project,
                        public_id,
                        expires_at=expires_at if expiring_key == "successor" else None,
                    ),
                ) as rotation:
                    env.clock.advance(seconds=1)
                    await holder.commit()
                    with pytest.raises(error):
                        await asyncio.wait_for(rotation, timeout=5)
                    await rotator.commit()

            assert await run(env, env.service.list_keys, project) == [issued.info]
            assert [event.action for event in env.events] == ["issued"]

    asyncio.run(exercise())


def test_last_used_is_updated_at_a_coarse_interval(migrated_database):
    async def last_used(env, project):
        (info,) = await run(env, env.service.list_keys, project)
        return info.last_used_at

    async def exercise():
        async with environment(last_used_interval=timedelta(minutes=5)) as env:
            project = await new_project(env)
            issued = await run(env, env.service.create, project)
            assert await last_used(env, project) is None

            first_use = env.clock.now
            await run(env, env.service.verify, issued.key)
            assert await last_used(env, project) == first_use
            env.clock.advance(minutes=4, seconds=59)
            await run(env, env.service.verify, issued.key)
            assert await last_used(env, project) == first_use
            env.clock.advance(seconds=1)
            await run(env, env.service.verify, issued.key)
            assert await last_used(env, project) == env.clock.now

            # Rejected keys do not count as use.
            env.clock.advance(hours=1)
            await rejection(env, format_key(issued.info.public_id, "0" * 64))
            assert await last_used(env, project) == env.clock.now - timedelta(hours=1)

    asyncio.run(exercise())


def test_pepper_versions_verify_side_by_side(migrated_database):
    async def exercise():
        async with environment() as env:
            project = await new_project(env)
            old = await run(env, env.service.create, project)
            assert old.info.pepper_version == 1

            both = Peppers(2, {1: PEPPER, 2: NEXT_PEPPER})
            async with environment(peppers=both) as upgraded:
                await run(upgraded, upgraded.service.verify, old.key)
                new = await run(upgraded, upgraded.service.create, project)
                assert new.info.pepper_version == 2
                await run(upgraded, upgraded.service.verify, new.key)

            retired = Peppers(2, {2: NEXT_PEPPER})
            async with environment(peppers=retired) as final:
                await run(final, final.service.verify, new.key)
                assert isinstance(await rejection(final, old.key), InvalidIngestKey)
            # The original configuration cannot verify keys of a later version.
            await rejection(env, new.key)

    asyncio.run(exercise())


def test_no_secret_reaches_database_logs_events_or_errors(migrated_database, caplog):
    caplog.set_level(logging.DEBUG)

    async def exercise():
        async with environment() as env:
            project = await new_project(env)
            other_project = await new_project(env)
            issued = await run(env, env.service.create, project)
            successor = await run(
                env,
                env.service.rotate,
                project,
                issued.info.public_id,
                overlap=timedelta(minutes=5),
            )
            revoked = await run(env, env.service.create, project)
            await run(env, env.service.revoke, project, revoked.info.public_id)
            parsed = parse_key(issued.key)
            attacker_guess = format_key(parsed.public_id, secrets.token_hex(32))
            unknown = format_key(secrets.token_hex(16), secrets.token_hex(32))
            keys = (issued.key, successor.key, revoked.key, attacker_guess, unknown)

            collected = []
            for key in (revoked.key, attacker_guess, unknown, "nxt_malformed"):
                error = await rejection(env, key, request_id="req-1234")
                collected.append(f"{error} {error!r} {error.args}")
            error = await rejection(env, issued.key, project_id=other_project)
            collected.append(f"{error} {error!r}")
            # A caller that mistakenly passes a key as the request id is not logged.
            await run(env, env.service.verify, successor.key, request_id=successor.key)
            await rejection(env, unknown, request_id=unknown)
            await run(env, env.service.list_keys, project)

            forbidden = secrets_of(*keys)
            assert_clean(await database_text(env), forbidden)
            assert_clean(caplog.text, forbidden)
            assert_clean(repr(env.events) + repr(env.service), forbidden)
            assert_clean("\n".join(collected), forbidden)
            logged = " ".join(record.getMessage() for record in caplog.records)
            assert "req-1234" in logged
            assert issued.info.public_id not in logged
            assert issued.info.public_id[:8] in logged

    asyncio.run(exercise())


def test_ingest_key_catalog_and_constraints(migrated_database, db_connect):
    async def exercise():
        async with db_connect(migrated_database) as connection:
            constraints = dict(
                (
                    await connection.execute(
                        sa.text("""
                            SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint
                            WHERE conrelid = 'public.ingest_keys'::regclass
                        """)
                    )
                )
                .tuples()
                .all()
            )
            assert constraints["pk_ingest_keys"] == "PRIMARY KEY (public_id)"
            assert constraints["fk_ingest_keys_project_id_projects"] == (
                "FOREIGN KEY (project_id) REFERENCES projects(id)"
            )
            assert {name for name in constraints if name.startswith("ck_")} == {
                "ck_ingest_keys_public_id",
                "ck_ingest_keys_digest",
                "ck_ingest_keys_pepper_version",
            }
            indexes = dict(
                (
                    await connection.execute(
                        sa.text("""
                            SELECT indexname, indexdef FROM pg_indexes
                            WHERE schemaname = 'public' AND tablename = 'ingest_keys'
                        """)
                    )
                )
                .tuples()
                .all()
            )
            assert set(indexes) == {"pk_ingest_keys", "ix_ingest_keys_project_id"}
            assert indexes["ix_ingest_keys_project_id"].endswith(
                "USING btree (project_id)"
            )

            project_id = uuid4()
            await connection.execute(
                sa.insert(Project).values(id=project_id, name="Synthetic project")
            )

            def row(**overrides):
                values = {
                    "public_id": secrets.token_hex(16),
                    "project_id": project_id,
                    "digest": bytes(32),
                    "pepper_version": 1,
                    "created_at": START,
                }
                return sa.insert(IngestKey).values(values | overrides)

            invalid = [
                ({"public_id": "A" * 32}, "23514", "ck_ingest_keys_public_id"),
                ({"public_id": "a" * 31}, "23514", "ck_ingest_keys_public_id"),
                ({"digest": bytes(31)}, "23514", "ck_ingest_keys_digest"),
                ({"digest": bytes(33)}, "23514", "ck_ingest_keys_digest"),
                ({"pepper_version": 0}, "23514", "ck_ingest_keys_pepper_version"),
                ({"pepper_version": 65536}, "23514", "ck_ingest_keys_pepper_version"),
                (
                    {"project_id": uuid4()},
                    "23503",
                    "fk_ingest_keys_project_id_projects",
                ),
            ]
            for overrides, sqlstate, constraint in invalid:
                with pytest.raises(DBAPIError) as rejected:
                    async with connection.begin_nested():
                        await connection.execute(row(**overrides))
                assert rejected.value.orig.sqlstate == sqlstate
                assert rejected.value.orig.__cause__.constraint_name == constraint
            duplicate = "c" * 32
            await connection.execute(row(public_id=duplicate))
            with pytest.raises(DBAPIError) as rejected:
                async with connection.begin_nested():
                    await connection.execute(row(public_id=duplicate))
            assert rejected.value.orig.sqlstate == "23505"

    asyncio.run(exercise())
