# API and job runner

[Repository map](../../docs/STRUCTURE.md)

One Python distribution owns the FastAPI app, storage and bounded evaluation runner.

## Bootstrap

The server bootstrap supports CPython 3.12.x and installs the `noinxtrace-server`
distribution with the `app` package. Its `.venv` and `uv.lock` are independent
of the SDK. The smoke test checks the installed package without starting a
service or opening a database connection.

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) 0.14.0.
Run these commands from the repository root:

```sh
cd apps/server
uv sync --locked --no-editable --python 3.12
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync pytest
```

## Planned contents

API, evaluation runner, database migrations and container image.

## Review checkpoint

Run integration tests against disposable PostgreSQL 16. Keep the runtime role separate from schema migration privileges.
