"""Synthetic fixtures shared by the HTTP and authentication tests."""

from dataclasses import replace
from typing import Annotated

import pytest
from fastapi import Depends
from fastapi.responses import JSONResponse

from app.api.v1.deps import IngestPrincipal, ingest_principal
from app.core.ingest_keys import Peppers
from app.core.settings import AuthSettings, PasswordSettings
from app.main import create_app

# Synthetic values for tests only.
ORIGIN = "https://dashboard.test"
OTHER_ORIGIN = "https://attacker.test"
PEPPER = "k7Qz3vLm9XtR2bWn5HcY8dFg1JsP4aEu6oVi0TyZ"


@pytest.fixture
def auth_settings():
    def build(**overrides):
        base = AuthSettings(
            allowed_origins=frozenset({ORIGIN}),
            passwords=PasswordSettings(),
        )
        return replace(base, **overrides) if overrides else base

    return build


@pytest.fixture
def peppers():
    return Peppers(1, {1: PEPPER})


@pytest.fixture
def probe_app(auth_settings, peppers):
    """Build an app with a probe route behind the ingest dependency."""

    def build(*, settings=None, session_factory=None, engine=None):
        app = create_app(
            settings=settings or auth_settings(),
            peppers=peppers,
            session_factory=session_factory,
            engine=engine,
        )

        async def probe(
            principal: Annotated[IngestPrincipal, Depends(ingest_principal)],
        ) -> JSONResponse:
            return JSONResponse({"project_id": str(principal.project_id)})

        app.add_api_route("/v1/_probe/ingest", probe, methods=["POST"])
        return app

    return build


class StubSession:
    """A session that proves the database was not used."""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    def begin(self):
        return self

    def __getattr__(self, name):
        raise AssertionError(f"database touched through {name}")


@pytest.fixture
def stub_session_factory():
    return StubSession
