"""Credential checks for the two HTTP surfaces.

Ingest routes accept only ``Authorization: Bearer <ingest key>``. Dashboard
routes accept only the session cookie. A dependency never looks at the other
credential, so neither one can stand in for the other. Every failure is the same
401 body.
"""

from dataclasses import dataclass, field
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.http import forbidden, request_id_of, unauthenticated
from app.core.authorization import Action, Credential, Role, is_allowed
from app.core.crypto import KeyRing
from app.core.ingest_keys import IngestKeyService, InvalidIngestKey, Peppers
from app.core.passwords import PasswordService
from app.core.sessions import (
    SessionPrincipal,
    SessionService,
    csrf_matches,
    is_well_formed_token,
)
from app.core.settings import AuthSettings, normalize_origin

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


@dataclass(frozen=True, slots=True)
class AppContext:
    """Server-owned state shared by every request. Built once at startup."""

    settings: AuthSettings
    peppers: Peppers = field(repr=False)
    session_factory: async_sessionmaker[AsyncSession]
    passwords: PasswordService
    sessions: SessionService
    ingest_keys: IngestKeyService
    keyring: KeyRing | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class IngestPrincipal:
    """A verified ingest key. The project comes from the key, never from input."""

    project_id: UUID
    key_id: str


@dataclass(frozen=True, slots=True)
class DashboardAuth:
    principal: SessionPrincipal
    token: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class ProjectAccess:
    auth: DashboardAuth
    project_id: UUID
    role: Role


def get_context(request: Request) -> AppContext:
    return request.app.state.context


def bearer_token(header: str | None) -> str | None:
    """Return the token of a ``Bearer`` header, or None for any other shape."""
    if header is None:
        return None
    scheme, separator, token = header.partition(" ")
    if scheme.lower() != "bearer" or not separator or not token or " " in token:
        return None
    return token


async def ingest_principal(request: Request) -> IngestPrincipal:
    """Authenticate an SDK request by its ingest key alone.

    The verification transaction commits before the route reads the body, so a
    slow upload never holds a database connection.
    """
    context = get_context(request)
    token = bearer_token(request.headers.get("authorization"))
    if token is None:
        raise unauthenticated(bearer=True)
    try:
        async with context.session_factory() as db, db.begin():
            verified = await context.ingest_keys.verify(
                db, token, request_id=request_id_of(request)
            )
    except InvalidIngestKey:
        raise unauthenticated(bearer=True) from None
    return IngestPrincipal(verified.project_id, verified.public_id)


def check_origin(request: Request, settings: AuthSettings) -> None:
    """Require an ``Origin`` header that names an allowed dashboard origin."""
    origin = normalize_origin(request.headers.get("origin"))
    if origin is None or origin not in settings.allowed_origins:
        raise forbidden()


async def dashboard_session(request: Request) -> DashboardAuth:
    """Authenticate a dashboard request by its session cookie alone.

    A state-changing method also needs an allowed ``Origin`` and the CSRF token
    for this session, checked after the session so anonymous callers see 401.
    """
    context = get_context(request)
    token = request.cookies.get(context.settings.session_cookie_name)
    if token is None or not is_well_formed_token(token):
        raise unauthenticated()
    async with context.session_factory() as db, db.begin():
        principal = await context.sessions.authenticate(db, token)
    if principal is None:
        raise unauthenticated()
    if request.method not in SAFE_METHODS:
        check_origin(request, context.settings)
        if not csrf_matches(token, request.headers.get("x-csrf-token")):
            raise forbidden()
    return DashboardAuth(principal, token)


def project_access(action: Action):
    """Build a dependency that resolves the caller's role in a path project.

    The role is read from the database on every request. A project the caller
    does not belong to, an unknown project and an insufficient role all give the
    same 403.
    """

    async def dependency(
        project_id: str,
        request: Request,
        auth: Annotated[DashboardAuth, Depends(dashboard_session)],
    ) -> ProjectAccess:
        context = get_context(request)
        try:
            parsed = UUID(project_id)
        except ValueError:
            raise forbidden() from None
        async with context.session_factory() as db, db.begin():
            role = await context.sessions.role_in_project(
                db, auth.principal.principal_id, parsed
            )
        if role is None or not is_allowed(action, Credential.SESSION, role):
            raise forbidden()
        return ProjectAccess(auth, parsed, role)

    return dependency
