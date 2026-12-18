"""Create the first administrator and recover a password from the host.

These functions are the only way to create a principal. They run from a local
command on the host with schema-owner database access, never through HTTP, and
no default account or password exists. The password comes from the operator or
from ``secrets``; it is never read from the environment or logged.
"""

import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.authorization import Role
from app.core.passwords import PasswordService
from app.core.sessions import (
    THROTTLE_USER_CONTEXT,
    USERNAME_PATTERN,
    normalize_username,
    throttle_key,
)
from app.db.models import AuthThrottle, BrowserSession, Membership, Principal, Project

# Fixed key for pg_advisory_xact_lock; serializes concurrent bootstrap runs.
_BOOTSTRAP_LOCK = 0x4E54_0006
MAX_PROJECT_NAME = 128


class BootstrapError(Exception):
    """The request cannot proceed. The message never includes a password."""


@dataclass(frozen=True, slots=True)
class BootstrapResult:
    principal_id: UUID
    project_id: UUID


def generate_password() -> str:
    """Return a random password of about 144 bits for the operator to store."""
    return secrets.token_urlsafe(18)


def _check_username(username: str) -> str:
    normalized = normalize_username(username)
    if USERNAME_PATTERN.fullmatch(normalized) is None:
        raise BootstrapError(
            "Username must be 3 to 64 characters: lowercase letters, digits, "
            "and . _ @ + -"
        )
    return normalized


async def create_first_administrator(
    session_factory: async_sessionmaker[AsyncSession],
    passwords: PasswordService,
    *,
    username: str,
    password: str,
    project_name: str,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> BootstrapResult:
    """Create one project and its first administrator. Refuse if any principal exists."""
    normalized = _check_username(username)
    project_name = project_name.strip()
    if not 1 <= len(project_name) <= MAX_PROJECT_NAME:
        raise BootstrapError(
            f"Project name must have 1 to {MAX_PROJECT_NAME} characters"
        )
    password_hash = await passwords.hash(password)
    now = clock()
    principal_id, project_id = uuid4(), uuid4()
    async with session_factory() as db, db.begin():
        await db.execute(sa.select(sa.func.pg_advisory_xact_lock(_BOOTSTRAP_LOCK)))
        existing = await db.scalar(sa.select(sa.func.count()).select_from(Principal))
        if existing:
            raise BootstrapError("A principal already exists; bootstrap is closed")
        await db.execute(
            sa.insert(Project).values(id=project_id, name=project_name, created_at=now)
        )
        await db.execute(
            sa.insert(Principal).values(
                id=principal_id,
                username=normalized,
                password_hash=password_hash,
                created_at=now,
            )
        )
        await db.execute(
            sa.insert(Membership).values(
                principal_id=principal_id,
                project_id=project_id,
                role=Role.ADMIN.value,
                created_at=now,
            )
        )
    return BootstrapResult(principal_id, project_id)


async def set_password(
    session_factory: async_sessionmaker[AsyncSession],
    passwords: PasswordService,
    *,
    username: str,
    password: str,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    """Replace a password, end every session and clear the login lockout of the account.

    The row stays locked until commit, so a login that verified the old password
    either finishes first (its session is revoked below) or sees the new hash and
    is rejected.
    """
    normalized = _check_username(username)
    password_hash = await passwords.hash(password)
    async with session_factory() as db, db.begin():
        principal_id = await db.scalar(
            sa.select(Principal.id)
            .where(Principal.username == normalized)
            .with_for_update()
        )
        if principal_id is None:
            raise BootstrapError("No such principal")
        await db.execute(
            sa.update(Principal)
            .where(Principal.id == principal_id)
            .values(password_hash=password_hash)
        )
        await db.execute(
            sa.update(BrowserSession)
            .where(
                BrowserSession.principal_id == principal_id,
                BrowserSession.revoked_at.is_(None),
            )
            .values(revoked_at=clock())
        )
        # Recovery also lifts a lockout an attacker may have provoked on this account.
        await db.execute(
            sa.delete(AuthThrottle).where(
                AuthThrottle.key_digest
                == throttle_key(THROTTLE_USER_CONTEXT, normalized)
            )
        )
