"""Token, digest, CSRF and address helpers that need no database."""

import hashlib

import pytest

from app.core.sessions import (
    TOKEN_PATTERN,
    address_scope,
    csrf_matches,
    csrf_token,
    is_well_formed_token,
    new_token,
    normalize_username,
    session_digest,
)


def test_tokens_are_random_and_well_formed():
    tokens = {new_token() for _ in range(200)}
    assert len(tokens) == 200
    assert all(TOKEN_PATTERN.fullmatch(token) for token in tokens)
    assert all(is_well_formed_token(token) for token in tokens)


@pytest.mark.parametrize(
    "value",
    [None, "", "a" * 42, "a" * 44, "a" * 42 + "=", "a" * 42 + " ", 5, b"x" * 43],
)
def test_malformed_tokens_are_rejected(value):
    assert not is_well_formed_token(value)


def test_digest_is_domain_separated_and_not_the_token():
    token = new_token()
    digest = session_digest(token)
    assert len(digest) == 32
    assert digest != hashlib.sha256(token.encode()).digest()
    assert token.encode() not in digest
    assert session_digest(token) == digest
    assert session_digest(new_token()) != digest


def test_csrf_token_is_bound_to_the_session():
    first, second = new_token(), new_token()
    assert csrf_token(first) == csrf_token(first)
    assert csrf_token(first) != csrf_token(second)
    assert first not in csrf_token(first)
    assert csrf_matches(first, csrf_token(first))
    assert not csrf_matches(first, csrf_token(second))


@pytest.mark.parametrize("value", [None, "", "x", "é" * 10, "a" * 500, 5, b"abc"])
def test_csrf_rejects_bad_values(value):
    assert not csrf_matches(new_token(), value)


def test_username_normalization():
    assert normalize_username("  Admin.User ") == "admin.user"
    assert len(normalize_username("a" * 1000)) == 256


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("203.0.113.9", "203.0.113.9"),
        ("2001:db8:1:2:aaaa:bbbb:cccc:dddd", "2001:db8:1:2::/64"),
        ("2001:db8:1:2:1111:2222:3333:4444", "2001:db8:1:2::/64"),
        ("::ffff:203.0.113.9", "203.0.113.9"),
        ("testclient", "unknown"),
        ("", "unknown"),
        (None, "unknown"),
    ],
)
def test_address_scope(host, expected):
    assert address_scope(host) == expected
