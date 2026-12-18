"""Argon2id password hashing for dashboard principals.

Parameters come from ``AuthSettings`` and are never fixed in code. Hashing runs
in worker threads behind a bound so concurrent logins cannot exhaust memory.
"""

import asyncio
import secrets
from dataclasses import dataclass

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError

from app.core.settings import PasswordSettings

MIN_PASSWORD_CHARACTERS = 12
MAX_PASSWORD_CHARACTERS = 256


class PasswordPolicyError(ValueError):
    """The password does not meet the policy. The message never echoes it."""


def check_password_policy(password: str) -> str:
    """Return the password if it is acceptable, else raise ``PasswordPolicyError``."""
    if not isinstance(password, str):
        raise PasswordPolicyError("Password must be a string")
    if len(password) < MIN_PASSWORD_CHARACTERS:
        raise PasswordPolicyError(
            f"Password must have at least {MIN_PASSWORD_CHARACTERS} characters"
        )
    if len(password) > MAX_PASSWORD_CHARACTERS:
        raise PasswordPolicyError(
            f"Password must have at most {MAX_PASSWORD_CHARACTERS} characters"
        )
    if len(set(password)) < 5:
        raise PasswordPolicyError("Password is too repetitive")
    return password


@dataclass(frozen=True, slots=True)
class PasswordCheck:
    valid: bool
    # A new hash when the stored one uses outdated parameters; else None.
    rehash: str | None = None


class PasswordService:
    """Hash and verify passwords with Argon2id. Create it inside the event loop."""

    def __init__(self, settings: PasswordSettings) -> None:
        self._hasher = PasswordHasher(
            time_cost=settings.time_cost,
            memory_cost=settings.memory_kib,
            parallelism=settings.parallelism,
            type=Type.ID,
        )
        self._slots = asyncio.Semaphore(settings.concurrency)
        # Verified against when the account does not exist, so both paths cost the same.
        self._dummy_hash = self._hasher.hash(secrets.token_urlsafe(24))

    async def hash(self, password: str) -> str:
        check_password_policy(password)
        async with self._slots:
            return await asyncio.to_thread(self._hasher.hash, password)

    async def verify(self, stored_hash: str | None, password: str) -> PasswordCheck:
        """Check a password. A missing hash spends the same time and returns invalid."""
        candidate = stored_hash if stored_hash is not None else self._dummy_hash
        # Bound the work an attacker can force with an oversized value.
        probe = password[: MAX_PASSWORD_CHARACTERS + 1]
        async with self._slots:
            outcome = await asyncio.to_thread(self._verify_sync, candidate, probe)
        if stored_hash is None or len(password) > MAX_PASSWORD_CHARACTERS:
            return PasswordCheck(False)
        return outcome

    def _verify_sync(self, candidate: str, password: str) -> PasswordCheck:
        try:
            self._hasher.verify(candidate, password)
        except (VerificationError, InvalidHashError):
            return PasswordCheck(False)
        rehash = None
        if self._hasher.check_needs_rehash(candidate):
            rehash = self._hasher.hash(password)
        return PasswordCheck(True, rehash)
