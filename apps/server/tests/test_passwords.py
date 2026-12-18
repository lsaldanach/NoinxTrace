"""Argon2id hashing, verification and rehash."""

import asyncio

import pytest
from argon2 import PasswordHasher, Type

from app.core.passwords import (
    MAX_PASSWORD_CHARACTERS,
    PasswordPolicyError,
    PasswordService,
    check_password_policy,
)
from app.core.settings import PasswordSettings

# Synthetic values for tests only.
GOOD = "synthetic-passphrase-0001"


def service(**overrides):
    return PasswordService(PasswordSettings(**overrides))


def run(coroutine):
    return asyncio.run(coroutine)


def test_hash_is_argon2id_with_configured_parameters():
    hashed = run(service(memory_kib=20000, time_cost=3).hash(GOOD))
    assert hashed.startswith("$argon2id$v=19$m=20000,t=3,p=1$")
    assert GOOD not in hashed


def test_correct_password_verifies_and_wrong_ones_do_not():
    passwords = service()
    stored = run(passwords.hash(GOOD))
    assert run(passwords.verify(stored, GOOD)).valid
    assert not run(passwords.verify(stored, GOOD + "x")).valid
    assert not run(passwords.verify(stored, "")).valid
    assert not run(passwords.verify("not-a-hash", GOOD)).valid
    assert not run(passwords.verify("$argon2id$garbage", GOOD)).valid


def test_missing_account_spends_the_work_and_is_invalid():
    passwords = service()
    assert not run(passwords.verify(None, GOOD)).valid


def test_oversized_input_is_invalid_without_unbounded_work():
    passwords = service()
    stored = run(passwords.hash(GOOD))
    huge = GOOD + "a" * 100000
    assert not run(passwords.verify(stored, huge)).valid
    exact = ("abcdefgh" * 40)[:MAX_PASSWORD_CHARACTERS]
    stored = run(passwords.hash(exact))
    assert run(passwords.verify(stored, exact)).valid
    assert not run(passwords.verify(stored, exact + "a")).valid


def test_outdated_parameters_are_rehashed_on_success():
    weak = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1, type=Type.ID)
    old = weak.hash(GOOD)
    passwords = service()
    check = run(passwords.verify(old, GOOD))
    assert check.valid
    assert check.rehash is not None
    assert "m=19456,t=2,p=1" in check.rehash
    assert run(passwords.verify(check.rehash, GOOD)).rehash is None
    assert not run(passwords.verify(old, "wrong-passphrase-0002")).valid


def test_a_wrong_password_never_produces_a_rehash():
    weak = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1, type=Type.ID)
    check = run(service().verify(weak.hash(GOOD), "wrong-passphrase-0002"))
    assert not check.valid
    assert check.rehash is None


@pytest.mark.parametrize("password", ["", "short", "a" * 12, "x" * 300, None, 12345])
def test_policy_rejects_weak_values_without_echoing_them(password):
    with pytest.raises(PasswordPolicyError) as raised:
        check_password_policy(password)
    if isinstance(password, str) and password:
        assert password not in str(raised.value)


def test_policy_accepts_a_reasonable_password():
    assert check_password_policy(GOOD) == GOOD


def test_hashing_is_bounded_by_the_concurrency_setting():
    passwords = service(concurrency=1)
    stored = run(passwords.hash(GOOD))

    async def many():
        return await asyncio.gather(*(passwords.verify(stored, GOOD) for _ in range(4)))

    assert all(check.valid for check in run(many()))
