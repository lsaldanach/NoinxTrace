# API and job runner

**Planned module** · [Repository map](../../docs/STRUCTURE.md)

One Python distribution owns the FastAPI app, storage and bounded evaluation runner.

## Planned contents

`app/`, `tests/`, `pyproject.toml`, `alembic.ini` and `Dockerfile`.

## Review checkpoint

Run integration tests against disposable PostgreSQL 16. Keep the runtime role separate from schema migration privileges.
