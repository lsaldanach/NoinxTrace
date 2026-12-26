"""Create and administer accounts and projects from the host.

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
from sqlalchemy.dialects.postgresql import insert as pg_insert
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
# Serializes account and membership changes, so two runs cannot both pass the
# last-administrator check.
_ACCOUNTS_LOCK = 0x4E54_0007
MAX_PROJECT_NAME = 128


class BootstrapError(Exception):
    """The request cannot proceed. The message never includes a password."""


@dataclass(frozen=True, slots=True)
class BootstrapResult:
    principal_id: UUID
    project_id: UUID


@dataclass(frozen=True, slots=True)
class UserRow:
    """One account and one of its memberships. An account without any has Nones."""

    username: str
    disabled: bool
    project_id: UUID | None
    project_name: str | None
    role: str | None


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


def _check_project_name(name: str) -> str:
    name = name.strip()
    if not 1 <= len(name) <= MAX_PROJECT_NAME:
        raise BootstrapError(
            f"Project name must have 1 to {MAX_PROJECT_NAME} characters"
        )
    return name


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
    project_name = _check_project_name(project_name)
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


async def _lock_accounts(db: AsyncSession) -> None:
    await db.execute(sa.select(sa.func.pg_advisory_xact_lock(_ACCOUNTS_LOCK)))


async def _lock_principal(db: AsyncSession, username: str) -> sa.Row:
    """Lock the account row, which login also locks before it opens a session."""
    row = (
        await db.execute(
            sa.select(Principal.id, Principal.disabled_at)
            .where(Principal.username == username)
            .with_for_update()
        )
    ).first()
    if row is None:
        raise BootstrapError("No such principal")
    return row


async def _check_project(db: AsyncSession, project_id: UUID) -> None:
    found = await db.scalar(sa.select(Project.id).where(Project.id == project_id))
    if found is None:
        raise BootstrapError("No such project")


async def _role_of(
    db: AsyncSession, principal_id: UUID, project_id: UUID
) -> str | None:
    return await db.scalar(
        sa.select(Membership.role).where(
            Membership.principal_id == principal_id,
            Membership.project_id == project_id,
        )
    )


async def _require_other_admin(
    db: AsyncSession, project_id: UUID, principal_id: UUID
) -> None:
    other = await db.scalar(
        sa.select(Membership.principal_id)
        .join(Principal, Principal.id == Membership.principal_id)
        .where(
            Membership.project_id == project_id,
            Membership.role == Role.ADMIN.value,
            Membership.principal_id != principal_id,
            Principal.disabled_at.is_(None),
        )
        .limit(1)
    )
    if other is None:
        raise BootstrapError(
            f"Refused: this is the last enabled administrator of project {project_id}"
        )


async def create_project(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    name: str,
    admin: str,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> UUID:
    """Create a project with an existing, enabled account as its administrator."""
    normalized = _check_username(admin)
    name = _check_project_name(name)
    project_id, now = uuid4(), clock()
    async with session_factory() as db, db.begin():
        await _lock_accounts(db)
        principal = await _lock_principal(db, normalized)
        if principal.disabled_at is not None:
            raise BootstrapError("That account is disabled")
        await db.execute(
            sa.insert(Project).values(id=project_id, name=name, created_at=now)
        )
        await db.execute(
            sa.insert(Membership).values(
                principal_id=principal.id,
                project_id=project_id,
                role=Role.ADMIN.value,
                created_at=now,
            )
        )
    return project_id


async def add_user(
    session_factory: async_sessionmaker[AsyncSession],
    passwords: PasswordService,
    *,
    username: str,
    password: str,
    project_id: UUID,
    role: Role,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    """Create an account and its first membership together."""
    normalized = _check_username(username)
    password_hash = await passwords.hash(password)
    now = clock()
    async with session_factory() as db, db.begin():
        await _lock_accounts(db)
        await _check_project(db, project_id)
        principal_id = await db.scalar(
            pg_insert(Principal)
            .values(
                id=uuid4(),
                username=normalized,
                password_hash=password_hash,
                created_at=now,
            )
            .on_conflict_do_nothing(index_elements=[Principal.username])
            .returning(Principal.id)
        )
        if principal_id is None:
            raise BootstrapError("That username already exists; use set-role")
        await db.execute(
            sa.insert(Membership).values(
                principal_id=principal_id,
                project_id=project_id,
                role=role.value,
                created_at=now,
            )
        )


async def set_role(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    username: str,
    project_id: UUID,
    role: Role,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    """Create or change one membership. Requests read the role, so it applies at once."""
    normalized = _check_username(username)
    async with session_factory() as db, db.begin():
        await _lock_accounts(db)
        principal = await _lock_principal(db, normalized)
        await _check_project(db, project_id)
        current = await _role_of(db, principal.id, project_id)
        if current is None:
            await db.execute(
                sa.insert(Membership).values(
                    principal_id=principal.id,
                    project_id=project_id,
                    role=role.value,
                    created_at=clock(),
                )
            )
            return
        demotes = current == Role.ADMIN.value and role is not Role.ADMIN
        if demotes and principal.disabled_at is None:
            await _require_other_admin(db, project_id, principal.id)
        await db.execute(
            sa.update(Membership)
            .where(
                Membership.principal_id == principal.id,
                Membership.project_id == project_id,
            )
            .values(role=role.value)
        )


async def remove_member(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    username: str,
    project_id: UUID,
) -> None:
    """Delete one membership. The account and its other memberships stay."""
    normalized = _check_username(username)
    async with session_factory() as db, db.begin():
        await _lock_accounts(db)
        principal = await _lock_principal(db, normalized)
        current = await _role_of(db, principal.id, project_id)
        if current is None:
            raise BootstrapError("That account is not a member of that project")
        if current == Role.ADMIN.value and principal.disabled_at is None:
            await _require_other_admin(db, project_id, principal.id)
        await db.execute(
            sa.delete(Membership).where(
                Membership.principal_id == principal.id,
                Membership.project_id == project_id,
            )
        )


async def disable_user(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    username: str,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    """Disable an account and revoke its sessions. Repeating keeps the first time."""
    normalized = _check_username(username)
    async with session_factory() as db, db.begin():
        await _lock_accounts(db)
        principal = await _lock_principal(db, normalized)
        now = clock()
        if principal.disabled_at is None:
            administered = await db.scalars(
                sa.select(Membership.project_id)
                .where(
                    Membership.principal_id == principal.id,
                    Membership.role == Role.ADMIN.value,
                )
                .order_by(Membership.project_id)
            )
            for project_id in administered.all():
                await _require_other_admin(db, project_id, principal.id)
            await db.execute(
                sa.update(Principal)
                .where(Principal.id == principal.id)
                .values(disabled_at=now)
            )
        await db.execute(
            sa.update(BrowserSession)
            .where(
                BrowserSession.principal_id == principal.id,
                BrowserSession.revoked_at.is_(None),
            )
            .values(revoked_at=now)
        )


async def enable_user(
    session_factory: async_sessionmaker[AsyncSession], *, username: str
) -> None:
    """Enable an account. Sessions revoked when it was disabled stay revoked."""
    normalized = _check_username(username)
    async with session_factory() as db, db.begin():
        await _lock_accounts(db)
        principal = await _lock_principal(db, normalized)
        await db.execute(
            sa.update(Principal)
            .where(Principal.id == principal.id)
            .values(disabled_at=None)
        )


async def list_users(
    session_factory: async_sessionmaker[AsyncSession],
) -> list[UserRow]:
    """Accounts with their project roles. Password hashes are not selected."""
    async with session_factory() as db, db.begin():
        rows = await db.execute(
            sa.select(
                Principal.username,
                Principal.disabled_at,
                Membership.project_id,
                Project.name,
                Membership.role,
            )
            .outerjoin(Membership, Membership.principal_id == Principal.id)
            .outerjoin(Project, Project.id == Membership.project_id)
            .order_by(Principal.username, Project.name, Membership.project_id)
        )
        return [
            UserRow(username, disabled_at is not None, project_id, name, role)
            for username, disabled_at, project_id, name, role in rows
        ]
