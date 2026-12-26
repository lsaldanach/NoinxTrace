"""Dashboard principals, login limits and server-side browser sessions.

A session token is 256 random bits shown to the browser once, in a cookie. The
database keeps only a SHA-256 digest, so a database dump holds no usable token.
Every check reads the database and caches nothing, so revocation, expiry and a
disabled account apply to the next request. The CSRF token is derived from the
session token and never stored.
"""

import base64
import hashlib
import hmac
import ipaddress
import logging
import math
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.authorization import Role
from app.core.passwords import PasswordService
from app.core.settings import AuthSettings
from app.db.models import AuthThrottle, BrowserSession, Membership, Principal, Project

logger = logging.getLogger("noinxtrace.sessions")

TOKEN_BYTES = 32
# token_urlsafe(32) yields 43 characters from this alphabet.
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")
USERNAME_PATTERN = re.compile(r"[a-z0-9][a-z0-9._@+-]{2,63}")
MAX_USERNAME_INPUT = 256
LAST_SEEN_INTERVAL = timedelta(seconds=30)
PRUNE_AFTER = timedelta(days=1)
THROTTLE_PRUNE_AFTER = timedelta(days=2)
THROTTLE_PRUNE_BATCH = 50

_SESSION_CONTEXT = b"noinxtrace.session.v1\0"
_CSRF_CONTEXT = b"noinxtrace.csrf.v1"
THROTTLE_USER_CONTEXT = b"noinxtrace.throttle.login-user.v1\0"
THROTTLE_ADDRESS_CONTEXT = b"noinxtrace.throttle.login-address.v1\0"
THROTTLE_DEVICE_CONTEXT = b"noinxtrace.throttle.login-device.v1\0"


def utcnow() -> datetime:
    return datetime.now(UTC)


def new_token() -> str:
    return secrets.token_urlsafe(TOKEN_BYTES)


def is_well_formed_token(value: object) -> bool:
    return isinstance(value, str) and TOKEN_PATTERN.fullmatch(value) is not None


def session_digest(token: str) -> bytes:
    """Return the SHA-256 digest stored for a session token."""
    return hashlib.sha256(_SESSION_CONTEXT + token.encode("ascii")).digest()


def csrf_token(session_token: str) -> str:
    """Derive the CSRF token for a session. A fresh session has a fresh token."""
    mac = hmac.new(session_token.encode("ascii"), _CSRF_CONTEXT, hashlib.sha256)
    return base64.urlsafe_b64encode(mac.digest()).rstrip(b"=").decode("ascii")


def csrf_matches(session_token: str, presented: object) -> bool:
    if not isinstance(presented, str) or len(presented) > 128:
        return False
    if not presented.isascii():
        return False
    return hmac.compare_digest(
        csrf_token(session_token).encode("ascii"), presented.encode("ascii")
    )


def normalize_username(value: str) -> str:
    return value.strip().lower()[:MAX_USERNAME_INPUT]


def address_scope(host: str | None) -> str:
    """Group IPv6 clients by /64 so rotating inside a prefix does not evade limits."""
    if not host:
        return "unknown"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return "unknown"
    if isinstance(address, ipaddress.IPv6Address):
        mapped = address.ipv4_mapped
        if mapped is not None:
            return str(mapped)
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return str(address)


@dataclass(frozen=True, slots=True)
class SessionPrincipal:
    """A browser session that passed every check on this request."""

    principal_id: UUID
    username: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class IssuedSession:
    """A new session. ``token`` is shown once and is never stored."""

    principal_id: UUID
    expires_at: datetime
    token: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class MembershipInfo:
    project_id: UUID
    project_name: str
    role: Role


@dataclass(frozen=True, slots=True)
class LoginSucceeded:
    session: IssuedSession
    username: str


@dataclass(frozen=True, slots=True)
class LoginRejected:
    """Wrong credentials. One outcome covers every cause."""


@dataclass(frozen=True, slots=True)
class LoginThrottled:
    retry_after: int


LoginOutcome = LoginSucceeded | LoginRejected | LoginThrottled


class SessionService:
    """Login, session lookup and revocation with PostgreSQL as the only state."""

    def __init__(
        self,
        settings: AuthSettings,
        passwords: PasswordService,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._settings = settings
        self._passwords = passwords
        self._factory = session_factory
        self._clock = clock

    def __repr__(self) -> str:
        return "SessionService()"

    async def login(
        self,
        username: str,
        password: str,
        *,
        address: str | None,
        replacing_token: str | None = None,
        request_id: str | None = None,
        device_nonce: str | None = None,
    ) -> LoginOutcome:
        """Check credentials under the login limits and open a session.

        The attempt is counted and committed before the password is checked, so
        parallel guesses cannot exceed the limit. No database connection is held
        while the password hash is computed.

        ``device_nonce`` comes from a verified device cookie for this username.
        Such an attempt is held against the device's own budget alone.
        """
        normalized = normalize_username(username)
        if device_nonce is None:
            user_key = throttle_key(THROTTLE_USER_CONTEXT, normalized)
            address_key = throttle_key(THROTTLE_ADDRESS_CONTEXT, address_scope(address))
            # Address first, then account: a blocked address must not add
            # failures to accounts, and one order keeps concurrent logins from
            # deadlocking.
            budgets = (
                (address_key, self._settings.login_max_failures_per_address),
                (user_key, self._settings.login_max_failures),
            )
            settled_key = user_key
        else:
            settled_key = throttle_key(THROTTLE_DEVICE_CONTEXT, device_nonce)
            budgets = ((settled_key, self._settings.login_max_failures),)
        async with self._factory() as db, db.begin():
            retry_after = await self._reserve(db, budgets)
        if retry_after is not None:
            logger.info(
                "login throttled retry_after=%d request_id=%s",
                retry_after,
                request_id or "-",
            )
            return LoginThrottled(retry_after)

        async with self._factory() as db, db.begin():
            account = await self._find_principal(db, normalized)
        stored = account.password_hash if account is not None else None
        check = await self._passwords.verify(stored, password)
        if account is None or not check.valid:
            logger.info("login rejected request_id=%s", request_id or "-")
            return LoginRejected()

        async with self._factory() as db, db.begin():
            # Lock the row set_password also locks, so a reset that commits first
            # is seen here and one that waits ends the session this login opens.
            current = await db.execute(
                sa.select(Principal.password_hash, Principal.disabled_at)
                .where(Principal.id == account.id)
                .with_for_update()
            )
            row = current.first()
            stale = (
                row is None
                or row.disabled_at is not None
                or row.password_hash != account.password_hash
            )
            if not stale:
                await self._settle_success(db, settled_key)
                if check.rehash is not None:
                    await db.execute(
                        sa.update(Principal)
                        .where(
                            Principal.id == account.id,
                            Principal.password_hash == account.password_hash,
                        )
                        .values(password_hash=check.rehash)
                    )
                issued = await self._open(db, account.id, replacing_token)
        if stale:
            logger.info("login rejected request_id=%s", request_id or "-")
            return LoginRejected()
        logger.info(
            "login succeeded principal=%s request_id=%s", account.id, request_id or "-"
        )
        return LoginSucceeded(issued, account.username)

    async def authenticate(
        self, db: AsyncSession, token: object
    ) -> SessionPrincipal | None:
        """Return the principal for a live session token, else None."""
        if not is_well_formed_token(token):
            return None
        assert isinstance(token, str)
        digest = session_digest(token)
        now = self._clock()
        row = (
            await db.execute(
                sa.select(BrowserSession, Principal)
                .join(Principal, Principal.id == BrowserSession.principal_id)
                .where(BrowserSession.token_digest == digest)
                .execution_options(populate_existing=True)
            )
        ).first()
        if row is None:
            return None
        stored, principal = row
        idle = timedelta(seconds=self._settings.session_idle_seconds)
        if (
            stored.revoked_at is not None
            or stored.expires_at <= now
            or stored.last_seen_at + idle <= now
            or principal.disabled_at is not None
        ):
            return None
        if now - stored.last_seen_at >= LAST_SEEN_INTERVAL:
            await db.execute(
                sa.update(BrowserSession)
                .where(
                    BrowserSession.token_digest == digest,
                    BrowserSession.revoked_at.is_(None),
                )
                .values(last_seen_at=now)
            )
        return SessionPrincipal(principal.id, principal.username, stored.expires_at)

    async def revoke(self, db: AsyncSession, token: str) -> None:
        """Revoke one session. Repeating it keeps the first revocation time."""
        await db.execute(
            sa.update(BrowserSession)
            .where(
                BrowserSession.token_digest == session_digest(token),
                BrowserSession.revoked_at.is_(None),
            )
            .values(revoked_at=self._clock())
        )

    async def revoke_all(self, db: AsyncSession, principal_id: UUID) -> None:
        await db.execute(
            sa.update(BrowserSession)
            .where(
                BrowserSession.principal_id == principal_id,
                BrowserSession.revoked_at.is_(None),
            )
            .values(revoked_at=self._clock())
        )

    async def role_in_project(
        self, db: AsyncSession, principal_id: UUID, project_id: UUID
    ) -> Role | None:
        """Return the active role of the principal in the project, if any."""
        value = await db.scalar(
            sa.select(Membership.role).where(
                Membership.principal_id == principal_id,
                Membership.project_id == project_id,
            )
        )
        return Role(value) if value is not None else None

    async def memberships(
        self, db: AsyncSession, principal_id: UUID
    ) -> list[MembershipInfo]:
        rows = await db.execute(
            sa.select(Membership.project_id, Project.name, Membership.role)
            .join(Project, Project.id == Membership.project_id)
            .where(Membership.principal_id == principal_id)
            .order_by(Project.name, Membership.project_id)
        )
        return [MembershipInfo(pid, name, Role(role)) for pid, name, role in rows]

    async def _find_principal(
        self, db: AsyncSession, normalized: str
    ) -> Principal | None:
        if USERNAME_PATTERN.fullmatch(normalized) is None:
            return None
        account = await db.scalar(
            sa.select(Principal)
            .where(Principal.username == normalized, Principal.disabled_at.is_(None))
            .execution_options(populate_existing=True)
        )
        return account

    async def _open(
        self, db: AsyncSession, principal_id: UUID, replacing_token: str | None
    ) -> IssuedSession:
        now = self._clock()
        token = new_token()
        expires_at = now + timedelta(seconds=self._settings.session_absolute_seconds)
        await db.execute(
            sa.insert(BrowserSession).values(
                token_digest=session_digest(token),
                principal_id=principal_id,
                created_at=now,
                expires_at=expires_at,
                last_seen_at=now,
            )
        )
        # A login always starts a fresh session ID; the one it replaces ends here.
        if replacing_token is not None and is_well_formed_token(replacing_token):
            await self.revoke(db, replacing_token)
        # Bound the live sessions of one principal. The oldest ones end first.
        surplus = (
            sa.select(BrowserSession.token_digest)
            .where(
                BrowserSession.principal_id == principal_id,
                BrowserSession.revoked_at.is_(None),
                BrowserSession.expires_at > now,
            )
            .order_by(BrowserSession.created_at.desc(), BrowserSession.token_digest)
            .offset(self._settings.session_max_active)
        )
        await db.execute(
            sa.update(BrowserSession)
            .where(BrowserSession.token_digest.in_(surplus))
            .values(revoked_at=now)
        )
        # Rows past their use carry no authority. Drop them so tables stay bounded.
        await db.execute(
            sa.delete(BrowserSession).where(
                sa.or_(
                    BrowserSession.expires_at < now - PRUNE_AFTER,
                    BrowserSession.revoked_at < now - PRUNE_AFTER,
                )
            )
        )
        return IssuedSession(principal_id, expires_at, token)

    async def _reserve(
        self, db: AsyncSession, budgets: tuple[tuple[bytes, int], ...]
    ) -> int | None:
        """Count one attempt per key until one is blocked. Return seconds to wait, or None if allowed."""
        now = self._clock()
        await self._prune_throttles(db, now)
        for key, limit in budgets:
            wait = await self._count_attempt(db, key, limit, now)
            if wait is not None:
                return wait
        return None

    async def _prune_throttles(self, db: AsyncSession, now: datetime) -> None:
        """Drop a bounded batch of rows past their use, skipping rows others hold.

        Throttle rows are written on every attempt, so pruning here keeps the table
        small even when no login ever succeeds. The cost per attempt is one index
        range scan limited to ``THROTTLE_PRUNE_BATCH`` rows.
        """
        stale = (
            sa.select(AuthThrottle.key_digest)
            .where(AuthThrottle.updated_at < now - THROTTLE_PRUNE_AFTER)
            .order_by(AuthThrottle.updated_at)
            .limit(THROTTLE_PRUNE_BATCH)
            .with_for_update(skip_locked=True)
        )
        await db.execute(
            sa.delete(AuthThrottle).where(AuthThrottle.key_digest.in_(stale))
        )

    async def _count_attempt(
        self, db: AsyncSession, key: bytes, limit: int, now: datetime
    ) -> int | None:
        await db.execute(
            pg_insert(AuthThrottle)
            .values(
                key_digest=key,
                failures=0,
                window_started_at=now,
                locked_until=None,
                updated_at=now,
            )
            .on_conflict_do_nothing()
        )
        row = await db.scalar(
            sa.select(AuthThrottle)
            .where(AuthThrottle.key_digest == key)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        assert row is not None
        if row.locked_until is not None and row.locked_until > now:
            return math.ceil((row.locked_until - now).total_seconds())
        window = timedelta(seconds=self._settings.login_window_seconds)
        failures = row.failures
        window_started_at = row.window_started_at
        if row.locked_until is not None or now - window_started_at >= window:
            failures, window_started_at = 0, now
        failures += 1
        locked_until = None
        wait = None
        if failures > limit:
            lockout = self._settings.login_lockout_seconds
            locked_until = now + timedelta(seconds=lockout)
            wait = lockout
        await db.execute(
            sa.update(AuthThrottle)
            .where(AuthThrottle.key_digest == key)
            .values(
                failures=failures,
                window_started_at=window_started_at,
                locked_until=locked_until,
                updated_at=now,
            )
        )
        return wait

    async def _settle_success(self, db: AsyncSession, key: bytes) -> None:
        """A correct password clears the account or device counter it was held on.

        The address counter keeps every attempt, so one address cannot make
        unlimited guesses against other accounts by interleaving a login it owns.
        A device login leaves the account counter as it is.
        """
        await db.execute(sa.delete(AuthThrottle).where(AuthThrottle.key_digest == key))


def throttle_key(context: bytes, value: str) -> bytes:
    return hashlib.sha256(context + value.encode("utf-8")).digest()
