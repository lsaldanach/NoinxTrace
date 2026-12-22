"""Project-scoped ingest keys: format, keyed digests, verification and lifecycle.

A key looks like ``nxt_<public id>_<secret>``. The public id is a random lookup
value. The secret carries 256 bits from ``secrets``. The database stores only
the public id, an HMAC-SHA-256 digest keyed with a server-held pepper, the
pepper version and lifecycle timestamps. Callers own the transaction.
"""

import hashlib
import hmac
import logging
import os
import re
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import NoReturn
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import IngestKey

logger = logging.getLogger("noinxtrace.ingest_keys")
UTC = timezone.utc  # noqa: UP017 - Required for Python 3.10 compatibility.

KEY_PREFIX = "nxt"
PUBLIC_ID_BYTES = 16
SECRET_BYTES = 32
KEY_LENGTH = len(KEY_PREFIX) + 1 + PUBLIC_ID_BYTES * 2 + 1 + SECRET_BYTES * 2
_KEY_PATTERN = re.compile(
    rf"{KEY_PREFIX}_([0-9a-f]{{{PUBLIC_ID_BYTES * 2}}})_([0-9a-f]{{{SECRET_BYTES * 2}}})"
)
_PUBLIC_ID_PATTERN = re.compile(rf"[0-9a-f]{{{PUBLIC_ID_BYTES * 2}}}")
_REQUEST_ID_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,64}")
_DIGEST_CONTEXT = b"noinxtrace.ingest-key.v1\0"
_DUMMY_DIGEST = bytes(hashlib.sha256().digest_size)
_LOG_PREFIX_LENGTH = 8

PEPPER_ENV = "NOINXTRACE_INGEST_KEY_PEPPER"
PEPPER_FILE_ENV = "NOINXTRACE_INGEST_KEY_PEPPER_FILE"
PEPPER_VERSION_ENV = "NOINXTRACE_INGEST_KEY_PEPPER_VERSION"
PREVIOUS_PEPPER_ENV = "NOINXTRACE_INGEST_KEY_PREVIOUS_PEPPER"
PREVIOUS_PEPPER_FILE_ENV = "NOINXTRACE_INGEST_KEY_PREVIOUS_PEPPER_FILE"
PREVIOUS_PEPPER_VERSION_ENV = "NOINXTRACE_INGEST_KEY_PREVIOUS_PEPPER_VERSION"
ROTATION_OVERLAP_ENV = "NOINXTRACE_INGEST_KEY_ROTATION_OVERLAP_SECONDS"

MIN_PEPPER_BYTES = 32
MAX_PEPPER_BYTES = 1024
MIN_DISTINCT_PEPPER_CHARACTERS = 8
MAX_PEPPER_VERSION = 65535
_PLACEHOLDER_FRAGMENTS = (
    "changeme",
    "change-me",
    "change_me",
    "replaceme",
    "replace-me",
    "replace_me",
    "placeholder",
    "example",
    "your-",
    "your_",
    "todo",
    "xxxx",
    "password",
    "pepper",
    "secret",
)

DEFAULT_ROTATION_OVERLAP = timedelta(days=1)
MAX_ROTATION_OVERLAP = timedelta(days=30)
MIN_LAST_USED_INTERVAL = timedelta(minutes=1)
DEFAULT_LAST_USED_INTERVAL = timedelta(minutes=5)


class IngestKeyError(Exception):
    """Base class for ingest key failures. Messages never include secrets."""


class PepperConfigError(IngestKeyError, RuntimeError):
    """The server pepper is missing or unsafe. Stop startup."""


class InvalidIngestKey(IngestKeyError):
    """Authentication failed. The same error covers every cause."""

    def __init__(self) -> None:
        super().__init__("Invalid ingest key")


class IngestKeyNotFound(IngestKeyError):
    """No key with this id exists in the project."""

    def __init__(self) -> None:
        super().__init__("Ingest key not found")


class IngestKeyStateError(IngestKeyError):
    """The key cannot be rotated in its current state."""


@dataclass(frozen=True, slots=True)
class ParsedKey:
    public_id: str
    secret: str = field(repr=False)


def utcnow() -> datetime:
    return datetime.now(UTC)


def format_key(public_id: str, secret: str) -> str:
    return f"{KEY_PREFIX}_{public_id}_{secret}"


def generate_key_parts() -> ParsedKey:
    return ParsedKey(
        public_id=secrets.token_hex(PUBLIC_ID_BYTES),
        secret=secrets.token_hex(SECRET_BYTES),
    )


def parse_key(value: object) -> ParsedKey | None:
    """Split a presented key. Return None for anything that is not well formed."""
    if not isinstance(value, str) or len(value) != KEY_LENGTH:
        return None
    match = _KEY_PATTERN.fullmatch(value)
    if match is None:
        return None
    return ParsedKey(public_id=match.group(1), secret=match.group(2))


def validate_pepper(value: str) -> str:
    """Return the pepper if it is long and random-looking, else raise."""
    if not isinstance(value, str):
        raise PepperConfigError("Ingest key pepper must be a string")
    if len(value.encode("utf-8")) < MIN_PEPPER_BYTES:
        raise PepperConfigError(
            f"Ingest key pepper must be at least {MIN_PEPPER_BYTES} bytes"
        )
    if len(value.encode("utf-8")) > MAX_PEPPER_BYTES:
        raise PepperConfigError(
            f"Ingest key pepper must be at most {MAX_PEPPER_BYTES} bytes"
        )
    lowered = value.lower()
    if len(set(value)) < MIN_DISTINCT_PEPPER_CHARACTERS or any(
        fragment in lowered for fragment in _PLACEHOLDER_FRAGMENTS
    ):
        raise PepperConfigError("Ingest key pepper looks like a placeholder")
    return value


def hash_secret(pepper: str, public_id: str, secret: str) -> bytes:
    """Return the 32-byte HMAC-SHA-256 digest bound to the public id."""
    message = (
        _DIGEST_CONTEXT + public_id.encode("ascii") + b"\0" + secret.encode("ascii")
    )
    return hmac.new(pepper.encode("utf-8"), message, hashlib.sha256).digest()


class Peppers:
    """Versioned peppers. The current one signs new keys; older ones only verify."""

    __slots__ = ("_values", "current_version")

    def __init__(self, current_version: int, values: Mapping[int, str]) -> None:
        if current_version not in values:
            raise PepperConfigError("Current ingest key pepper version is missing")
        for version, pepper in values.items():
            if not 1 <= version <= MAX_PEPPER_VERSION:
                raise PepperConfigError("Ingest key pepper version is out of range")
            validate_pepper(pepper)
        if len(set(values.values())) != len(values):
            raise PepperConfigError("Ingest key peppers must differ per version")
        self.current_version = current_version
        self._values = dict(values)

    @property
    def versions(self) -> tuple[int, ...]:
        return tuple(sorted(self._values))

    def digest(self, version: int, public_id: str, secret: str) -> bytes | None:
        pepper = self._values.get(version)
        if pepper is None:
            return None
        return hash_secret(pepper, public_id, secret)

    def __repr__(self) -> str:
        return (
            f"Peppers(current_version={self.current_version}, versions={self.versions})"
        )

    def __reduce__(self) -> object:
        raise TypeError("Peppers cannot be serialized")


def _read_pepper_source(
    environ: Mapping[str, str], name: str, file_name: str
) -> str | None:
    direct = environ.get(name)
    path = environ.get(file_name)
    if direct and path:
        raise PepperConfigError(f"Set only one of {name} and {file_name}")
    if path:
        try:
            with open(path, "rb") as handle:
                raw = handle.read(MAX_PEPPER_BYTES + 1)
            value = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            raise PepperConfigError(f"{file_name} cannot be read") from None
        if value != value.strip():
            raise PepperConfigError(f"{file_name} contains surrounding whitespace")
        return value
    return direct or None


def _read_version(environ: Mapping[str, str], name: str, default: int | None) -> int:
    value = environ.get(name)
    if not value:
        if default is None:
            raise PepperConfigError(f"Set {name}")
        return default
    if not (value.isascii() and value.isdigit()):
        raise PepperConfigError(f"{name} must be a positive integer")
    version = int(value)
    if not 1 <= version <= MAX_PEPPER_VERSION:
        raise PepperConfigError(f"{name} is out of range")
    return version


def load_peppers(environ: Mapping[str, str] | None = None) -> Peppers:
    """Read and validate the pepper configuration. Call it once at startup.

    The current pepper comes from ``NOINXTRACE_INGEST_KEY_PEPPER`` or from the
    file named by ``NOINXTRACE_INGEST_KEY_PEPPER_FILE``. An optional previous
    pepper keeps older keys valid while they are re-issued. Raises
    ``PepperConfigError`` without echoing any pepper value.
    """
    environ = os.environ if environ is None else environ
    current = _read_pepper_source(environ, PEPPER_ENV, PEPPER_FILE_ENV)
    if current is None:
        raise PepperConfigError(f"Set {PEPPER_ENV} or {PEPPER_FILE_ENV}")
    current_version = _read_version(environ, PEPPER_VERSION_ENV, default=1)
    values = {current_version: current}
    previous = _read_pepper_source(
        environ, PREVIOUS_PEPPER_ENV, PREVIOUS_PEPPER_FILE_ENV
    )
    if previous is not None:
        previous_version = _read_version(environ, PREVIOUS_PEPPER_VERSION_ENV, None)
        if previous_version == current_version:
            raise PepperConfigError("Previous and current pepper versions must differ")
        values[previous_version] = previous
    return Peppers(current_version, values)


def load_rotation_overlap(environ: Mapping[str, str] | None = None) -> timedelta:
    """Read the rotation overlap window in seconds, bounded by the maximum."""
    environ = os.environ if environ is None else environ
    value = environ.get(ROTATION_OVERLAP_ENV)
    if not value:
        return DEFAULT_ROTATION_OVERLAP
    if not (value.isascii() and value.isdigit()):
        raise ValueError(f"{ROTATION_OVERLAP_ENV} must be a non-negative integer")
    return check_overlap(timedelta(seconds=int(value)))


def check_overlap(overlap: timedelta) -> timedelta:
    if not timedelta(0) <= overlap <= MAX_ROTATION_OVERLAP:
        raise ValueError(
            f"Rotation overlap must be between 0 and {MAX_ROTATION_OVERLAP.days} days"
        )
    return overlap


@dataclass(frozen=True, slots=True)
class IngestKeyInfo:
    """Key metadata. It never carries the secret or the digest."""

    public_id: str
    project_id: UUID
    pepper_version: int
    created_at: datetime
    expires_at: datetime | None
    last_used_at: datetime | None
    revoked_at: datetime | None
    rotated_at: datetime | None


@dataclass(frozen=True, slots=True)
class IssuedIngestKey:
    """Result of creating a key. ``key`` is shown once and is never stored."""

    info: IngestKeyInfo
    key: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class VerifiedIngestKey:
    public_id: str
    project_id: UUID


@dataclass(frozen=True, slots=True)
class IngestKeyEvent:
    """Pre-commit audit intent with a short slice of the public id."""

    action: str
    project_id: UUID
    key_prefix: str
    at: datetime
    successor_prefix: str | None = None


def key_prefix(public_id: str) -> str:
    return public_id[:_LOG_PREFIX_LENGTH]


def is_public_id(value: str) -> bool:
    """Whether ``value`` has exactly the form of an issued public id."""
    return _PUBLIC_ID_PATTERN.fullmatch(value) is not None


def log_event(action: str, public_id: str) -> None:
    """Log a lifecycle intent before the caller commits it."""
    logger.info("ingest key %s phase=pre_commit key=%s", action, key_prefix(public_id))


def _info(row: IngestKey) -> IngestKeyInfo:
    return IngestKeyInfo(
        public_id=row.public_id,
        project_id=row.project_id,
        pepper_version=row.pepper_version,
        created_at=row.created_at,
        expires_at=row.expires_at,
        last_used_at=row.last_used_at,
        revoked_at=row.revoked_at,
        rotated_at=row.rotated_at,
    )


def _aware(value: datetime, name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value.astimezone(UTC)


class IngestKeyService:
    """Create, verify, rotate and revoke ingest keys.

    Every method uses the caller's session and leaves commit and rollback to the
    caller. Issuance, rotation and revocation logs and ``audit`` callbacks record
    pre-commit intents. A later rollback leaves those records in place. An audit
    callback exception propagates to the caller, who must roll back.
    """

    def __init__(
        self,
        peppers: Peppers,
        *,
        clock: Callable[[], datetime] = utcnow,
        audit: Callable[[IngestKeyEvent], None] | None = None,
        rotation_overlap: timedelta = DEFAULT_ROTATION_OVERLAP,
        last_used_interval: timedelta = DEFAULT_LAST_USED_INTERVAL,
    ) -> None:
        self._rotation_overlap = check_overlap(rotation_overlap)
        if last_used_interval < MIN_LAST_USED_INTERVAL:
            raise ValueError("last_used_interval must be at least one minute")
        self._peppers = peppers
        self._clock = clock
        self._now()
        self._audit = audit
        self._last_used_interval = last_used_interval

    def __repr__(self) -> str:
        return f"IngestKeyService(peppers={self._peppers!r})"

    def _now(self) -> datetime:
        return _aware(self._clock(), "clock")

    async def create(
        self,
        session: AsyncSession,
        project_id: UUID,
        *,
        expires_at: datetime | None = None,
    ) -> IssuedIngestKey:
        now = self._now()
        expires_at = self._check_expiry(expires_at, now)
        issued = await self._insert(session, project_id, now, expires_at)
        self._emit("issued", project_id, issued.info.public_id, now)
        return issued

    async def verify(
        self,
        session: AsyncSession,
        presented: object,
        *,
        project_id: UUID | None = None,
        request_id: str | None = None,
    ) -> VerifiedIngestKey:
        """Authenticate a presented key, or raise ``InvalidIngestKey``.

        Pass ``project_id`` to require that the key belongs to that project.
        Checks status at lookup and again under a row lock when a usage update
        is due. Updates ``last_used_at`` at most once per interval.
        """
        parsed = parse_key(presented)
        if parsed is None:
            self._dummy_compare("0" * (PUBLIC_ID_BYTES * 2), "0" * (SECRET_BYTES * 2))
            self._reject("malformed", None, request_id)
        row = await self._load(session, parsed.public_id, project_id=None, lock=False)
        if row is None:
            self._dummy_compare(parsed.public_id, parsed.secret)
            self._reject("unknown", parsed.public_id, request_id)
        candidate = self._peppers.digest(
            row.pepper_version, parsed.public_id, parsed.secret
        )
        if candidate is None:
            self._dummy_compare(parsed.public_id, parsed.secret)
            self._reject("retired_pepper", parsed.public_id, request_id)
        if not hmac.compare_digest(candidate, bytes(row.digest)):
            self._reject("mismatch", parsed.public_id, request_id)
        if project_id is not None and row.project_id != project_id:
            self._reject("foreign_project", parsed.public_id, request_id)
        now = self._now()
        self._require_active(row, now, request_id)
        await self._touch(session, row, now, request_id)
        return VerifiedIngestKey(public_id=row.public_id, project_id=row.project_id)

    async def rotate(
        self,
        session: AsyncSession,
        project_id: UUID,
        public_id: str,
        *,
        overlap: timedelta | None = None,
        expires_at: datetime | None = None,
    ) -> IssuedIngestKey:
        """Issue a successor. The predecessor stays valid for ``overlap`` only.

        The successor does not inherit the predecessor's expiry; pass
        ``expires_at`` to set one.
        """
        overlap = self._rotation_overlap if overlap is None else check_overlap(overlap)
        row = await self._load(session, public_id, project_id=project_id, lock=True)
        now = self._now()
        expires_at = self._check_expiry(expires_at, now)
        if row is None:
            raise IngestKeyNotFound
        if row.revoked_at is not None or (
            row.expires_at is not None and row.expires_at <= now
        ):
            raise IngestKeyStateError("Ingest key is not active")
        if row.rotated_at is not None:
            raise IngestKeyStateError("Ingest key was already rotated")
        successor = await self._insert(session, project_id, now, expires_at)
        cutoff = now + overlap
        if row.expires_at is not None:
            cutoff = min(cutoff, row.expires_at)
        await session.execute(
            sa.update(IngestKey)
            .where(IngestKey.public_id == public_id)
            .values(rotated_at=now, expires_at=cutoff)
        )
        self._emit(
            "rotated", project_id, public_id, now, successor=successor.info.public_id
        )
        return successor

    async def revoke(
        self, session: AsyncSession, project_id: UUID, public_id: str
    ) -> IngestKeyInfo:
        """Revoke a key. Repeating the call keeps the first revocation time."""
        row = await self._load(session, public_id, project_id=project_id, lock=True)
        if row is None:
            raise IngestKeyNotFound
        if row.revoked_at is None:
            now = self._now()
            await session.execute(
                sa.update(IngestKey)
                .where(IngestKey.public_id == public_id)
                .values(revoked_at=now)
            )
            self._emit("revoked", project_id, public_id, now)
            row = await self._load(
                session, public_id, project_id=project_id, lock=False
            )
        return _info(row)

    async def list_keys(
        self, session: AsyncSession, project_id: UUID
    ) -> list[IngestKeyInfo]:
        rows = await session.scalars(
            sa.select(IngestKey)
            .where(IngestKey.project_id == project_id)
            .order_by(IngestKey.created_at.desc(), IngestKey.public_id)
            .execution_options(populate_existing=True)
        )
        return [_info(row) for row in rows]

    async def _insert(
        self,
        session: AsyncSession,
        project_id: UUID,
        now: datetime,
        expires_at: datetime | None,
    ) -> IssuedIngestKey:
        parts = generate_key_parts()
        version = self._peppers.current_version
        digest = self._peppers.digest(version, parts.public_id, parts.secret)
        await session.execute(
            sa.insert(IngestKey).values(
                public_id=parts.public_id,
                project_id=project_id,
                digest=digest,
                pepper_version=version,
                created_at=now,
                expires_at=expires_at,
            )
        )
        info = IngestKeyInfo(
            public_id=parts.public_id,
            project_id=project_id,
            pepper_version=version,
            created_at=now,
            expires_at=expires_at,
            last_used_at=None,
            revoked_at=None,
            rotated_at=None,
        )
        return IssuedIngestKey(info=info, key=format_key(parts.public_id, parts.secret))

    async def _load(
        self,
        session: AsyncSession,
        public_id: str,
        *,
        project_id: UUID | None,
        lock: bool,
    ) -> IngestKey | None:
        if _PUBLIC_ID_PATTERN.fullmatch(public_id) is None:
            return None
        statement = sa.select(IngestKey).where(IngestKey.public_id == public_id)
        if project_id is not None:
            statement = statement.where(IngestKey.project_id == project_id)
        if lock:
            statement = statement.with_for_update()
        # Skip the identity map so a revocation made elsewhere is always seen.
        statement = statement.execution_options(populate_existing=True)
        return await session.scalar(statement)

    async def _touch(
        self,
        session: AsyncSession,
        row: IngestKey,
        now: datetime,
        request_id: str | None,
    ) -> None:
        if not self._touch_due(row, now):
            return
        public_id = row.public_id
        # Refresh under the same lock used by revoke and rotate. A parallel
        # verification may also have recorded usage since the first read.
        current = await self._load(
            session, public_id, project_id=row.project_id, lock=True
        )
        if current is None:
            self._reject("unknown", public_id, request_id)
        now = self._now()
        self._require_active(current, now, request_id)
        if not self._touch_due(current, now):
            return
        await session.execute(
            sa.update(IngestKey)
            .where(IngestKey.public_id == public_id)
            .values(last_used_at=now)
        )

    def _touch_due(self, row: IngestKey, now: datetime) -> bool:
        return (
            row.last_used_at is None
            or now - row.last_used_at >= self._last_used_interval
        )

    def _require_active(
        self, row: IngestKey, now: datetime, request_id: str | None
    ) -> None:
        if row.revoked_at is not None:
            self._reject("revoked", row.public_id, request_id)
        if row.expires_at is not None and row.expires_at <= now:
            self._reject("expired", row.public_id, request_id)

    def _dummy_compare(self, public_id: str, secret: str) -> None:
        digest = self._peppers.digest(self._peppers.current_version, public_id, secret)
        hmac.compare_digest(digest, _DUMMY_DIGEST)

    def _reject(
        self, reason: str, public_id: str | None, request_id: str | None
    ) -> NoReturn:
        # Only a validated public id prefix and a validated opaque request id are logged.
        if request_id is None or _REQUEST_ID_PATTERN.fullmatch(request_id) is None:
            request_id = "-"
        logger.log(
            logging.DEBUG if reason == "malformed" else logging.INFO,
            "ingest key rejected reason=%s key=%s request_id=%s",
            reason,
            key_prefix(public_id) if public_id else "-",
            request_id,
        )
        raise InvalidIngestKey

    def _check_expiry(
        self, expires_at: datetime | None, now: datetime
    ) -> datetime | None:
        if expires_at is None:
            return None
        expires_at = _aware(expires_at, "expires_at")
        if expires_at <= now:
            raise ValueError("expires_at must be in the future")
        return expires_at

    def _emit(
        self,
        action: str,
        project_id: UUID,
        public_id: str,
        at: datetime,
        *,
        successor: str | None = None,
    ) -> None:
        prefix = key_prefix(public_id)
        log_event(action, public_id)
        if self._audit is not None:
            self._audit(
                IngestKeyEvent(
                    action=action,
                    project_id=project_id,
                    key_prefix=prefix,
                    at=at,
                    successor_prefix=key_prefix(successor) if successor else None,
                )
            )
