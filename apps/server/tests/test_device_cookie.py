"""Device cookie values: what verifies, and what is treated as no cookie."""

from datetime import UTC, datetime, timedelta

import pytest

from app.core.device_cookies import (
    DEVICE_COOKIE_SECONDS,
    MAX_DEVICE_COOKIE_CHARACTERS,
    device_nonce,
    issue_device_cookie,
)
from app.core.ingest_keys import Peppers

# Synthetic peppers for tests only.
FIRST = "k7Qz3vLm9XtR2bWn5HcY8dFg1JsP4aEu6oVi0TyZ"
SECOND = "Zq8Nf2Kd6Vw1Lx9Tb4Rm7Hj3Sg5Pc0YaUe2Io8Bn"
PEPPERS = Peppers(1, {1: FIRST})
NOW = datetime(2030, 1, 1, tzinfo=UTC)


def test_a_value_verifies_for_its_username_and_carries_a_fresh_nonce():
    values = [issue_device_cookie(PEPPERS, "first-user", NOW) for _ in range(2)]
    nonces = [device_nonce(PEPPERS, "first-user", value, NOW) for value in values]
    assert all(nonces) and nonces[0] != nonces[1]
    for value, nonce in zip(values, nonces, strict=True):
        assert value.split(".")[1] == nonce
        assert "first-user" not in value
        assert len(value) <= MAX_DEVICE_COOKIE_CHARACTERS


def test_it_expires():
    value = issue_device_cookie(PEPPERS, "first-user", NOW)
    end = NOW + timedelta(seconds=DEVICE_COOKIE_SECONDS)
    assert device_nonce(PEPPERS, "first-user", value, end - timedelta(seconds=1))
    assert device_nonce(PEPPERS, "first-user", value, end) is None


def _changed(value, index):
    parts = value.split(".")
    old = parts[index]
    parts[index] = ("1" if old[0] != "1" else "2") + old[1:]
    return ".".join(parts)


@pytest.mark.parametrize(
    "mangle",
    [
        lambda value: None,
        lambda value: "",
        lambda value: "v1",
        lambda value: value + "A",
        lambda value: value + ".x",
        lambda value: value.replace("v1.", "v2."),
        lambda value: value * 3,
        lambda value: "v1." + "A" * 100_000,
        lambda value: _changed(value, 1),
        lambda value: _changed(value, 2),
        lambda value: _changed(value, 3),
        lambda value: value.rsplit(".", 1)[0] + "." + "\u00e9" * 43,
    ],
)
def test_anything_else_is_no_cookie(mangle):
    value = issue_device_cookie(PEPPERS, "first-user", NOW)
    assert device_nonce(PEPPERS, "first-user", mangle(value), NOW) is None


def test_another_username_or_pepper_does_not_verify():
    value = issue_device_cookie(PEPPERS, "first-user", NOW)
    assert device_nonce(PEPPERS, "second-user", value, NOW) is None
    assert device_nonce(Peppers(1, {1: SECOND}), "first-user", value, NOW) is None


def test_the_previous_pepper_still_verifies():
    value = issue_device_cookie(PEPPERS, "first-user", NOW)
    rotated = Peppers(2, {1: FIRST, 2: SECOND})
    assert device_nonce(rotated, "first-user", value, NOW)
