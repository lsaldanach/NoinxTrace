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

## Run and bootstrap

`app.main:create_app` is an ASGI factory. It reads and validates every
server-owned setting before it returns, so an invalid pepper, origin list or
cookie setting stops the process at startup. Interactive API docs and the
schema endpoint are off.

```sh
uv run --no-sync python -m app.cli bootstrap --username <name> --project-name <name> --generate-password
uv run --no-sync python -m app.cli set-password --username <name> --generate-password
uv run --no-sync uvicorn app.main:create_app --factory
```

There is no default account and no HTTP bootstrap route. `bootstrap` runs on
the host with the schema owner's `NOINXTRACE_DATABASE_URL`, refuses when any
principal exists, and creates the first project, administrator and membership
in one transaction. Without `--generate-password` it asks twice on a hidden
prompt. With it, the password is printed once on standard output and never
logged, stored or taken from arguments or the environment. `set-password`
replaces a password and ends every session of that account. The serving process
uses the runtime role, which cannot create accounts. See
[Runtime boundaries](app/core/README.md#dashboard-sessions) for settings.

Dependencies added for this: `fastapi` (HTTP framework named by the
architecture), `argon2-cffi` (Argon2id, which the standard library lacks) and,
for tests only, `httpx2` (the client Starlette's test client uses).

## Planned contents

Evaluation runner and container image.

## Review checkpoint

Run integration tests against disposable PostgreSQL 16. Keep the runtime role separate from schema migration privileges.
