"""Synthetic fixtures shared by the HTTP and authentication tests."""

from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Annotated
from unittest.mock import AsyncMock

import pytest
from fastapi import Depends
from fastapi.responses import JSONResponse

from app.api.v1.deps import IngestPrincipal, ingest_principal
from app.api.v1.ingest import get_quota
from app.core.ingest_keys import Peppers
from app.core.settings import AuthSettings, PasswordSettings
from app.db.admission import AdmissionBusy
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
def probe_app(auth_settings, peppers, monkeypatch):
    """Build an app with a probe route behind the ingest dependency."""

    def build(*, settings=None, session_factory=None, engine=None):
        app = create_app(
            settings=settings or auth_settings(),
            peppers=peppers,
            session_factory=session_factory,
            engine=engine,
        )
        quota = AsyncMock()
        quota.take.return_value = None
        app.dependency_overrides[get_quota] = lambda: quota

        taken = Counter()

        @asynccontextmanager
        async def local_slot(sessions, *slots):
            # Unit double for the PostgreSQL slots, proven in tests/replicas.
            if any(taken[scope] >= limit for scope, limit in slots):
                raise AdmissionBusy
            scopes = [scope for scope, _ in slots]
            taken.update(scopes)
            try:
                yield
            finally:
                taken.subtract(scopes)

        monkeypatch.setattr("app.api.v1.ingest.held_slot", local_slot)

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
