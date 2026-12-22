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

For the container setup, see [Local Compose](../../docs/LOCAL-COMPOSE.md).

`app.main:create_app` is an ASGI factory. It reads and validates every
server-owned setting before it returns, so an invalid pepper, origin list or
cookie setting stops the process at startup. Interactive API docs and the
schema endpoint are off.

```sh
uv run --no-sync python -m app.cli bootstrap --username <name> --project-name <name> --generate-password
uv run --no-sync python -m app.cli set-password --username <name> --generate-password
uv run --no-sync python -m app.cli set-search --project-id <uuid> --enable
uv run --no-sync uvicorn app.main:create_app --factory
```

`python -m app.seed` loads deterministic synthetic traces for two projects on a
local stack. See [its description](../../README.md#seed-two-synthetic-projects).
It runs through `make seed` and needs an administrator from `bootstrap`.

There is no default account and no HTTP bootstrap route. `bootstrap` runs on
the host with the schema owner's `NOINXTRACE_DATABASE_URL`, refuses when any
principal exists, and creates the first project, administrator and membership
in one transaction. Without `--generate-password` it asks twice on a hidden
prompt. With it, both commands require an interactive terminal on standard
output and display the generated password once there. If standard output is
non-interactive, the command exits with status 1 before accessing the database.
Rerun in an interactive terminal or omit the flag to type a password. `set-password`
replaces a password and ends every session of that account. The serving process
uses the runtime role, which cannot create accounts. `set-search` (also a host
command run as the schema owner) enables or disables the opt-in text search of
one project; `--disable` deletes that project's stored search text. See
[Read paths and search](app/read/README.md#prompt-and-response-search).
For settings see
[Runtime boundaries](app/core/README.md#dashboard-sessions).

## Behind a reverse proxy

For the single-host Compose setup, see the [operator hardening guide](../../docs/HARDENING.md#1-expose-the-stack-through-a-tls-reverse-proxy).

The app trusts no forwarded header. It takes the client address from the ASGI
connection and checks `Host` against `NOINXTRACE_ALLOWED_HOSTS` (default: the
hosts of `NOINXTRACE_ALLOWED_ORIGINS`; set it when the API is served on another
host name). A request with another `Host` gets `403 forbidden`.

Behind a proxy, every connection comes from the proxy's address unless uvicorn
is told to trust it:

```sh
uvicorn app.main:create_app --factory --proxy-headers --forwarded-allow-ips=<proxy IP>
```

- Without `--proxy-headers`, all clients share one per-address login budget, so
  one abusive client can lock out everyone behind that proxy.
- With `--forwarded-allow-ips=*`, or a list that includes untrusted senders,
  any client can forge `X-Forwarded-For` and pick its own address, which
  defeats the per-address limit. List only the proxy's IP, and have the proxy
  overwrite (not append to) the header. Never expose the app port directly.

## Operational notes

- The per-account lock (5 failures in 15 minutes by default) means anyone who
  knows a username can keep that account locked by failing on purpose. The
  per-address limit slows one source but not a distributed one. To recover, an
  operator on the host runs `set-password` for the account: it replaces the
  password, ends its sessions and clears that account's lockout. Without it,
  a lockout ends on its own after `NOINXTRACE_LOGIN_LOCKOUT_SECONDS`.
- Use `--generate-password` from a private, unrecorded terminal. Pipes and
  redirected output are refused. Store the password in a password manager at
  once, and if it was exposed, replace it with `set-password`.

Dependencies added for this: `fastapi` (HTTP framework named by the
architecture), `argon2-cffi` (Argon2id, which the standard library lacks) and,
for tests only, `httpx2` (the client Starlette's test client uses).

## Review checkpoint

Run integration tests against disposable PostgreSQL 16. Keep the runtime role separate from schema migration privileges.

Dataset endpoints require schema revision `0008_datasets` and the
[runtime grants](app/db/README.md#runtime-grants). See the
[dataset contract](../../docs/CONTRACTS.md#dataset-revisions) for the API and
capture deletion behavior.

NT-25 provides [offline deterministic evaluators](app/evaluators/README.md)
as a Python library for authorized case values.

### Regression runs

The [evaluation run API and offline command](app/evaluation/README.md) require
schema revision `0010_eval_runs`, the evaluation [runtime grants](app/db/README.md#regression-runs)
and a `project_job_budgets` row for each project (a zero limit is enough, because runs
never call a provider or spend). Run one queued run offline with
`python -m app.cli regress --project-id <uuid> --run-id <uuid>`.

### Model replay configuration

The [replay API](app/api/v1/README.md#model-replay) requires schema revision
`0009_replay` and owner-provisioned [project policy and budget](app/db/README.md#replay).
The provider allowlist is empty by default. To configure the OpenAI adapter,
set `NOINXTRACE_REPLAY_OPENAI_MODELS` to a comma-separated list of approved
model IDs and inject `NOINXTRACE_REPLAY_OPENAI_API_KEY` into the server
environment from secret storage. The adapter uses the fixed OpenAI chat
completions endpoint, a ten-second total deadline and a 64 KiB response cap.
Use a current USD price for each allowed model. A provider's billing and
tokenization can differ from the local estimate.

This server API is available through the direct server origin. The dashboard
proxy and UI need their own replay integration.

The same destination list and key serve the opt-in
[model judge](app/evaluation/README.md#model-judge), which stays off until the
schema owner also approves a model for a project.
