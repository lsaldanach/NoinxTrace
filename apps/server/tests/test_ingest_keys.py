"""Ingest key format, digest and pepper tests that need no database."""

import asyncio
import logging
import pickle
import re
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.core import ingest_keys
from app.core.ingest_keys import (
    KEY_LENGTH,
    IngestKeyInfo,
    IngestKeyService,
    IngestKeyStateError,
    InvalidIngestKey,
    IssuedIngestKey,
    ParsedKey,
    PepperConfigError,
    Peppers,
    format_key,
    generate_key_parts,
    hash_secret,
    load_peppers,
    load_rotation_overlap,
    parse_key,
    validate_pepper,
)
from app.db.models import IngestKey

# Synthetic values for tests only.
PEPPER = "k7Qz3vLm9XtR2bWn5HcY8dFg1JsP4aEu6oVi0TyZ"
OTHER_PEPPER = "B2nW8eRt5YuI1oPa7SdF3gHj9KlZ4xCv6QmN0bTy"
ENV = {ingest_keys.PEPPER_ENV: PEPPER}


def test_generated_key_has_documented_shape():
    parts = generate_key_parts()
    key = format_key(parts.public_id, parts.secret)
    assert len(key) == KEY_LENGTH
    assert re.fullmatch(r"nxt_[0-9a-f]{32}_[0-9a-f]{64}", key)
    # 64 hex characters carry 256 bits, at least the 128 bits required.
    assert len(bytes.fromhex(parts.secret)) * 8 >= 128


def test_generated_keys_are_unique():
    seen = {generate_key_parts() for _ in range(200)}
    assert len({part.public_id for part in seen}) == 200
    assert len({part.secret for part in seen}) == 200


def test_parse_round_trip():
    parts = generate_key_parts()
    parsed = parse_key(format_key(parts.public_id, parts.secret))
    assert parsed == parts


@pytest.mark.parametrize(
    "value",
    [
        None,
        b"nxt_" + b"a" * 97,
        42,
        "",
        "nxt_",
        "nxt_" + "a" * 32 + "_" + "b" * 63,
        "nxt_" + "a" * 32 + "_" + "b" * 65,
        "nxt_" + "a" * 32 + "_" + "b" * 64 + "\n",
        " nxt_" + "a" * 32 + "_" + "b" * 64,
        "NXT_" + "a" * 32 + "_" + "b" * 64,
        "nxt_" + "A" * 32 + "_" + "b" * 64,
        "nxt_" + "a" * 32 + "_" + "B" * 64,
        "nxt_" + "g" * 32 + "_" + "b" * 64,
        "nxt_" + "a" * 32 + "-" + "b" * 64,
        "key_" + "a" * 32 + "_" + "b" * 64,
        "nxt_" + "a" * 31 + "_" + "b" * 65,
    ],
)
def test_parse_rejects_malformed_keys(value):
    assert parse_key(value) is None


def test_digest_is_keyed_bound_and_fixed_length():
    first = hash_secret(PEPPER, "a" * 32, "b" * 64)
    assert len(first) == 32
    assert first == hash_secret(PEPPER, "a" * 32, "b" * 64)
    assert first != hash_secret(OTHER_PEPPER, "a" * 32, "b" * 64)
    assert first != hash_secret(PEPPER, "c" * 32, "b" * 64)
    assert first != hash_secret(PEPPER, "a" * 32, "d" * 64)
    assert b"b" * 64 not in first


def test_secrets_stay_out_of_repr_str_and_pickle():
    parts = generate_key_parts()
    key = format_key(parts.public_id, parts.secret)
    info = IngestKeyInfo(
        public_id=parts.public_id,
        project_id=None,
        pepper_version=1,
        created_at=None,
        expires_at=None,
        last_used_at=None,
        revoked_at=None,
        rotated_at=None,
    )
    issued = IssuedIngestKey(info=info, key=key)
    peppers = Peppers(1, {1: PEPPER})
    for value in (parts, issued, peppers, IngestKeyService(peppers)):
        for text in (repr(value), str(value), f"{value}", f"{value!r}"):
            assert parts.secret not in text
            assert key not in text
            assert PEPPER not in text
    with pytest.raises(TypeError) as error:
        pickle.dumps(peppers)
    assert PEPPER not in str(error.value)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "short-but-random-Xk3",
        "a" * 40,
        "ab" * 20,
        "changeme-" + "q7Zk3vLm9XtR2bWn5HcY8dFg1Js",
        "CHANGE_ME" + "q7Zk3vLm9XtR2bWn5HcY8dFg1Js",
        "replace-me-" + "q7Zk3vLm9XtR2bWn5HcY8dFg",
        "your-pepper-here-0123456789abcdef",
        "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx1",
        "Example-Pepper-Value-1234567890abcd",
    ],
)
def test_validate_pepper_refuses_weak_or_placeholder_values(value):
    with pytest.raises(PepperConfigError) as error:
        validate_pepper(value)
    assert not value or value not in str(error.value)


def test_validate_pepper_refuses_oversized_and_non_text_values():
    with pytest.raises(PepperConfigError):
        validate_pepper("k7Qz3vLm9X" * 200)
    with pytest.raises(PepperConfigError):
        validate_pepper(None)


def test_validate_pepper_accepts_random_values():
    assert validate_pepper(PEPPER) == PEPPER


def test_missing_pepper_stops_startup():
    with pytest.raises(PepperConfigError):
        load_peppers({})
    with pytest.raises(PepperConfigError):
        load_peppers({ingest_keys.PEPPER_ENV: ""})


def test_pepper_from_environment_and_default_version():
    peppers = load_peppers(ENV)
    assert peppers.current_version == 1
    assert peppers.versions == (1,)
    assert peppers.digest(1, "a" * 32, "b" * 64) == hash_secret(
        PEPPER, "a" * 32, "b" * 64
    )
    assert peppers.digest(2, "a" * 32, "b" * 64) is None


def test_pepper_from_file_uses_the_exact_value(tmp_path):
    path = tmp_path / "pepper"
    path.write_bytes(PEPPER.encode())
    peppers = load_peppers({ingest_keys.PEPPER_FILE_ENV: str(path)})
    assert peppers.digest(1, "a" * 32, "b" * 64) == hash_secret(
        PEPPER, "a" * 32, "b" * 64
    )


@pytest.mark.parametrize("whitespace", [" ", "\t", "\r\n", "\n", "\u00a0"])
@pytest.mark.parametrize("before", [True, False], ids=["leading", "trailing"])
@pytest.mark.parametrize("previous", [False, True], ids=["current", "previous"])
def test_pepper_file_rejects_surrounding_whitespace(
    tmp_path, whitespace, before, previous
):
    path = tmp_path / "pepper"
    value = whitespace + PEPPER if before else PEPPER + whitespace
    path.write_bytes(value.encode())
    if previous:
        env = {
            ingest_keys.PEPPER_ENV: OTHER_PEPPER,
            ingest_keys.PREVIOUS_PEPPER_FILE_ENV: str(path),
            ingest_keys.PREVIOUS_PEPPER_VERSION_ENV: "2",
        }
    else:
        env = {ingest_keys.PEPPER_FILE_ENV: str(path)}
    with pytest.raises(PepperConfigError, match="surrounding whitespace") as error:
        load_peppers(env)
    assert PEPPER not in str(error.value)


def test_pepper_file_errors_name_the_variable_only(tmp_path):
    missing = tmp_path / "missing"
    with pytest.raises(PepperConfigError) as error:
        load_peppers({ingest_keys.PEPPER_FILE_ENV: str(missing)})
    assert str(missing) not in str(error.value)
    binary = tmp_path / "binary"
    binary.write_bytes(b"\xff\xfe" * 40)
    with pytest.raises(PepperConfigError):
        load_peppers({ingest_keys.PEPPER_FILE_ENV: str(binary)})
    huge = tmp_path / "huge"
    huge.write_bytes(b"k7Qz3vLm9X" * 500)
    with pytest.raises(PepperConfigError):
        load_peppers({ingest_keys.PEPPER_FILE_ENV: str(huge)})


def test_pepper_value_and_file_together_are_refused(tmp_path):
    path = tmp_path / "pepper"
    path.write_text(PEPPER)
    with pytest.raises(PepperConfigError):
        load_peppers({**ENV, ingest_keys.PEPPER_FILE_ENV: str(path)})


def test_invalid_environment_pepper_does_not_echo_value():
    value = "too-short-synthetic"
    with pytest.raises(PepperConfigError) as error:
        load_peppers({ingest_keys.PEPPER_ENV: value})
    assert value not in str(error.value)
    assert value not in repr(error.value)


@pytest.mark.parametrize("version", ["0", "-1", "65536", "one", "1.5", "١"])
def test_invalid_pepper_version_is_refused(version):
    with pytest.raises(PepperConfigError):
        load_peppers({**ENV, ingest_keys.PEPPER_VERSION_ENV: version})


def test_previous_pepper_verifies_older_versions():
    peppers = load_peppers(
        {
            ingest_keys.PEPPER_ENV: OTHER_PEPPER,
            ingest_keys.PEPPER_VERSION_ENV: "2",
            ingest_keys.PREVIOUS_PEPPER_ENV: PEPPER,
            ingest_keys.PREVIOUS_PEPPER_VERSION_ENV: "1",
        }
    )
    assert peppers.current_version == 2
    assert peppers.versions == (1, 2)
    assert peppers.digest(1, "a" * 32, "b" * 64) == hash_secret(
        PEPPER, "a" * 32, "b" * 64
    )
    assert peppers.digest(2, "a" * 32, "b" * 64) == hash_secret(
        OTHER_PEPPER, "a" * 32, "b" * 64
    )


def test_previous_pepper_needs_a_distinct_version_and_value():
    base = {
        ingest_keys.PEPPER_ENV: OTHER_PEPPER,
        ingest_keys.PEPPER_VERSION_ENV: "2",
        ingest_keys.PREVIOUS_PEPPER_ENV: PEPPER,
    }
    with pytest.raises(PepperConfigError):
        load_peppers(base)
    with pytest.raises(PepperConfigError):
        load_peppers({**base, ingest_keys.PREVIOUS_PEPPER_VERSION_ENV: "2"})
    with pytest.raises(PepperConfigError):
        load_peppers(
            {
                **base,
                ingest_keys.PREVIOUS_PEPPER_ENV: OTHER_PEPPER,
                ingest_keys.PREVIOUS_PEPPER_VERSION_ENV: "1",
            }
        )


def test_rotation_overlap_is_configurable_and_bounded():
    assert load_rotation_overlap({}) == ingest_keys.DEFAULT_ROTATION_OVERLAP
    env = ingest_keys.ROTATION_OVERLAP_ENV
    assert load_rotation_overlap({env: "3600"}) == timedelta(hours=1)
    assert load_rotation_overlap({env: "0"}) == timedelta(0)
    maximum = int(ingest_keys.MAX_ROTATION_OVERLAP.total_seconds())
    assert load_rotation_overlap({env: str(maximum)}) == (
        ingest_keys.MAX_ROTATION_OVERLAP
    )
    for value in (str(maximum + 1), "-1", "soon"):
        with pytest.raises(ValueError):
            load_rotation_overlap({env: value})
    with pytest.raises(ValueError):
        IngestKeyService(Peppers(1, {1: PEPPER}), rotation_overlap=timedelta(days=365))


def test_naive_clock_is_rejected_at_construction():
    naive = datetime(2030, 1, 1, tzinfo=timezone(timedelta(hours=1))).replace(
        tzinfo=None
    )
    with pytest.raises(ValueError, match="clock must be timezone-aware"):
        IngestKeyService(Peppers(1, {1: PEPPER}), clock=lambda: naive)


@pytest.mark.parametrize("interval", [timedelta(seconds=n) for n in (-1, 0, 59)])
def test_last_used_interval_rejects_values_below_one_minute(interval):
    with pytest.raises(
        ValueError, match="last_used_interval must be at least one minute"
    ):
        IngestKeyService(Peppers(1, {1: PEPPER}), last_used_interval=interval)


def test_last_used_interval_accepts_one_minute():
    IngestKeyService(Peppers(1, {1: PEPPER}), last_used_interval=timedelta(minutes=1))


@pytest.mark.parametrize(
    ("expiring_key", "error", "message"),
    [
        ("predecessor", IngestKeyStateError, "Ingest key is not active"),
        ("successor", ValueError, "expires_at must be in the future"),
    ],
)
def test_rotate_checks_expiry_after_the_locked_load(expiring_key, error, message):
    now = datetime(2030, 1, 1, tzinfo=timezone(timedelta(hours=1)))
    expires_at = now + timedelta(seconds=1)
    service = IngestKeyService(Peppers(1, {1: PEPPER}), clock=lambda: now)
    row = IngestKey(
        public_id="a" * 32,
        project_id=uuid4(),
        expires_at=expires_at if expiring_key == "predecessor" else None,
    )
    session = AsyncMock()

    async def locked_load(statement):
        nonlocal now
        assert str(statement).endswith("FOR UPDATE")
        now = expires_at
        return row

    session.scalar.side_effect = locked_load
    with pytest.raises(error, match=message):
        asyncio.run(
            service.rotate(
                session,
                row.project_id,
                row.public_id,
                expires_at=expires_at if expiring_key == "successor" else None,
            )
        )

    session.scalar.assert_awaited_once()
    session.execute.assert_not_called()


def test_revoke_timestamps_the_change_after_the_locked_load():
    now = datetime(2030, 1, 1, tzinfo=timezone(timedelta(0)))
    after_lock = now + timedelta(seconds=1)
    events = []
    service = IngestKeyService(
        Peppers(1, {1: PEPPER}), clock=lambda: now, audit=events.append
    )
    row = IngestKey(public_id="a" * 32, project_id=uuid4())
    session = AsyncMock()

    async def load(statement):
        nonlocal now
        if str(statement).endswith("FOR UPDATE"):
            now = after_lock
        return row

    async def update(statement):
        row.revoked_at = statement.compile().params["revoked_at"]

    session.scalar.side_effect = load
    session.execute.side_effect = update
    result = asyncio.run(service.revoke(session, row.project_id, row.public_id))

    assert result.revoked_at == after_lock
    (event,) = events
    assert event.at == after_lock


@pytest.mark.parametrize("change", ["revoked", "expired"])
def test_verify_refuses_to_touch_a_key_that_became_inactive(change):
    now = datetime(2030, 1, 1, tzinfo=timezone(timedelta(hours=1)))
    expires_at = now + timedelta(seconds=1)
    after_lock = expires_at if change == "expired" else now
    readings = iter((now, now, after_lock))
    peppers = Peppers(1, {1: PEPPER})
    service = IngestKeyService(peppers, clock=lambda: next(readings))
    public_id, secret = "a" * 32, "b" * 64
    fields = {
        "public_id": public_id,
        "project_id": uuid4(),
        "pepper_version": 1,
        "digest": peppers.digest(1, public_id, secret),
        "expires_at": expires_at,
    }
    first = IngestKey(**fields)
    refreshed = IngestKey(**fields, revoked_at=now if change == "revoked" else None)
    session = AsyncMock()
    session.scalar.side_effect = [first, refreshed]

    with pytest.raises(InvalidIngestKey):
        asyncio.run(service.verify(session, format_key(public_id, secret)))

    _, lock = session.scalar.await_args_list
    assert str(lock.args[0]).endswith("FOR UPDATE")
    session.execute.assert_not_called()


def test_malformed_key_is_logged_only_at_debug(caplog):
    service = IngestKeyService(Peppers(1, {1: PEPPER}))
    session = AsyncMock()
    with (
        caplog.at_level(logging.DEBUG, logger=ingest_keys.logger.name),
        pytest.raises(InvalidIngestKey),
    ):
        asyncio.run(
            service.verify(session, "synthetic-malformed", request_id="req-test")
        )

    (record,) = caplog.records
    assert record.levelno == logging.DEBUG
    assert record.getMessage() == (
        "ingest key rejected reason=malformed key=- request_id=req-test"
    )
    session.scalar.assert_not_called()
    session.execute.assert_not_called()


def test_parsed_key_type_is_immutable():
    parsed = ParsedKey("a" * 32, "b" * 64)
    with pytest.raises(AttributeError):
        parsed.secret = "c" * 64
