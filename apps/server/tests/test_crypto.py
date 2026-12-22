"""Envelope primitives: round trip, tampering, context binding and key loading."""

import base64
from uuid import uuid4

import pytest

from app.core.crypto import (
    KEKS_ENV,
    KEKS_FILE_ENV,
    CryptoError,
    KeyRing,
    keyed_fingerprint,
    load_keyring,
    seal,
    unseal,
)

# Synthetic keys for tests only.
KEY = bytes(range(32))
OTHER = bytes(range(32, 64))
MARKER = b'{"state":"captured","value":"synthetic marker"}'


def context(**changes):
    base = {
        "key_id": uuid4(),
        "project_id": uuid4(),
        "trace_id": uuid4(),
        "span_id": uuid4(),
        "column": "input",
    }
    return base | changes


def test_round_trip_uses_a_fresh_nonce():
    bound = context()
    first, second = seal(KEY, MARKER, **bound), seal(KEY, MARKER, **bound)
    assert first != second and first[1:13] != second[1:13]
    assert b"synthetic" not in first
    assert unseal(KEY, first, **bound) == MARKER
    assert unseal(KEY, second, **bound) == MARKER
    assert len(first) == len(MARKER) + 1 + 12 + 16


@pytest.mark.parametrize(
    "field", ["key_id", "project_id", "trace_id", "span_id", "column"]
)
def test_a_value_moved_to_another_place_fails(field):
    bound = context()
    sealed = seal(KEY, MARKER, **bound)
    moved = bound | {field: "output" if field == "column" else uuid4()}
    with pytest.raises(CryptoError) as error:
        unseal(KEY, sealed, **moved)
    assert "synthetic" not in str(error.value)


@pytest.mark.parametrize("index", [0, 1, 13, -1])
def test_tampering_and_a_wrong_key_fail(index):
    bound = context()
    sealed = bytearray(seal(KEY, MARKER, **bound))
    with pytest.raises(CryptoError):
        unseal(OTHER, bytes(sealed), **bound)
    sealed[index] ^= 1
    with pytest.raises(CryptoError):
        unseal(KEY, bytes(sealed), **bound)
    for broken in (b"", b"\x01", MARKER):
        with pytest.raises(CryptoError):
            unseal(KEY, broken, **bound)


def test_wrapped_keys_are_bound_to_project_id_and_purpose():
    ring = KeyRing("one", {"one": KEY})
    project, key_id = uuid4(), uuid4()
    kek_id, nonce, wrapped = ring.wrap(project, key_id, "data", OTHER)
    assert kek_id == "one" and OTHER not in wrapped
    assert ring.unwrap(project, key_id, "data", kek_id, nonce, wrapped) == OTHER
    for arguments in (
        (uuid4(), key_id, "data"),
        (project, uuid4(), "data"),
        (project, key_id, "fingerprint"),
    ):
        with pytest.raises(CryptoError):
            ring.unwrap(*arguments, kek_id, nonce, wrapped)
    for wrong in (KeyRing("one", {"one": OTHER}), KeyRing("two", {"two": KEY})):
        with pytest.raises(CryptoError):
            wrong.unwrap(project, key_id, "data", kek_id, nonce, wrapped)
    assert repr(KEY) not in repr(ring)


def test_keyed_fingerprint_depends_on_the_key():
    assert keyed_fingerprint(KEY, b"digest") != keyed_fingerprint(OTHER, b"digest")


def entry(key_id, key=KEY):
    return f"{key_id}:{base64.b64encode(key).decode()}"


def test_keyring_loading(tmp_path):
    assert load_keyring({}) is None
    ring = load_keyring({KEKS_ENV: f"{entry('new', OTHER)},{entry('old')}"})
    assert ring.current == "new" and ring.keys == {"new": OTHER, "old": KEY}
    path = tmp_path / "keks"
    path.write_text(f"{entry('a')}\r\n{entry('b', OTHER)}\n", newline="")
    ring = load_keyring({KEKS_FILE_ENV: str(path)})
    assert ring.current == "a" and set(ring.keys) == {"a", "b"}


@pytest.mark.parametrize(
    "value",
    [
        " ",
        "no-separator",
        "id:not base64!",
        entry("short", KEY[:16]),
        entry("bad id"),
        f"{entry('same')} {entry('same')}",
        entry("x" * 33),
    ],
)
def test_an_invalid_key_list_stops_without_echoing_it(value):
    with pytest.raises(CryptoError) as error:
        load_keyring({KEKS_ENV: value})
    assert base64.b64encode(KEY).decode()[:12] not in str(error.value)


def test_two_key_sources_or_a_missing_file_are_refused(tmp_path):
    with pytest.raises(CryptoError):
        load_keyring({KEKS_ENV: entry("a"), KEKS_FILE_ENV: str(tmp_path / "x")})
    with pytest.raises(CryptoError):
        load_keyring({KEKS_FILE_ENV: str(tmp_path / "missing")})
