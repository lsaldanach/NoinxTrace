"""Dashboard login, session status and logout."""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.api.http import ApiError, read_json, request_id_of, unauthenticated
from app.api.v1.deps import (
    AppContext,
    DashboardAuth,
    check_origin,
    dashboard_session,
    get_context,
)
from app.core.device_cookies import (
    DEVICE_COOKIE_SECONDS,
    device_nonce,
    issue_device_cookie,
)
from app.core.sessions import (
    IssuedSession,
    LoginRejected,
    LoginSucceeded,
    LoginThrottled,
    csrf_token,
    normalize_username,
)

router = APIRouter(prefix="/v1")


class LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(max_length=256)
    password: str = Field(max_length=1024)


async def _session_payload(
    context: AppContext,
    *,
    principal_id: UUID,
    username: str,
    expires_at: datetime,
    token: str,
) -> dict:
    async with context.session_factory() as db, db.begin():
        memberships = await context.sessions.memberships(db, principal_id)
    return {
        "principal": {"id": str(principal_id), "username": username},
        "csrf_token": csrf_token(token),
        "expires_at": expires_at.isoformat(),
        "idle_timeout_seconds": context.settings.session_idle_seconds,
        "memberships": [
            {
                "project_id": str(item.project_id),
                "name": item.project_name,
                "role": item.role.value,
            }
            for item in memberships
        ],
    }


def _set_cookie(response: Response, context: AppContext, issued: IssuedSession) -> None:
    response.set_cookie(
        context.settings.session_cookie_name,
        issued.token,
        max_age=context.settings.session_absolute_seconds,
        path="/",
        secure=context.settings.cookie_secure,
        httponly=True,
        samesite="strict",
    )


def _set_device_cookie(response: Response, context: AppContext, username: str) -> None:
    response.set_cookie(
        context.settings.device_cookie_name,
        issue_device_cookie(context.peppers, username, datetime.now(UTC)),
        max_age=DEVICE_COOKIE_SECONDS,
        path="/",
        secure=context.settings.cookie_secure,
        httponly=True,
        samesite="strict",
    )


def _clear_cookie(response: Response, context: AppContext) -> None:
    response.delete_cookie(
        context.settings.session_cookie_name,
        path="/",
        secure=context.settings.cookie_secure,
        httponly=True,
        samesite="strict",
    )


@router.post("/session")
async def login(request: Request) -> Response:
    """Exchange a username and password for a server-side session cookie."""
    context = get_context(request)
    check_origin(request, context.settings)
    body = await read_json(request, LoginBody)
    outcome = await context.sessions.login(
        body.username,
        body.password,
        address=request.client.host if request.client else None,
        replacing_token=request.cookies.get(context.settings.session_cookie_name),
        request_id=request_id_of(request),
        device_nonce=device_nonce(
            context.peppers,
            normalize_username(body.username),
            request.cookies.get(context.settings.device_cookie_name),
            datetime.now(UTC),
        ),
    )
    if isinstance(outcome, LoginThrottled):
        raise ApiError(
            429, "rate_limited", headers={"Retry-After": str(outcome.retry_after)}
        )
    if isinstance(outcome, LoginRejected):
        raise unauthenticated()
    assert isinstance(outcome, LoginSucceeded)
    issued = outcome.session
    payload = await _session_payload(
        context,
        principal_id=issued.principal_id,
        username=outcome.username,
        expires_at=issued.expires_at,
        token=issued.token,
    )
    response = JSONResponse(payload)
    # The session cookie stays first: the bundled scripts read the first one.
    _set_cookie(response, context, issued)
    _set_device_cookie(response, context, outcome.username)
    return response


@router.get("/session")
async def current_session(
    request: Request, auth: Annotated[DashboardAuth, Depends(dashboard_session)]
) -> Response:
    """Describe the current session and return its CSRF token."""
    context = get_context(request)
    payload = await _session_payload(
        context,
        principal_id=auth.principal.principal_id,
        username=auth.principal.username,
        expires_at=auth.principal.expires_at,
        token=auth.token,
    )
    return JSONResponse(payload)


@router.delete("/session")
async def logout(
    request: Request, auth: Annotated[DashboardAuth, Depends(dashboard_session)]
) -> Response:
    """Revoke the session on the server and clear the cookie."""
    context = get_context(request)
    async with context.session_factory() as db, db.begin():
        await context.sessions.revoke(db, auth.token)
    response = Response(status_code=204)
    _clear_cookie(response, context)
    return response
