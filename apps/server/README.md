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
uv sync --locked --no-editable --python 3.12 --extra otlp
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync pytest
```

Database tests need a [disposable PostgreSQL 16 setup](../../CONTRIBUTING.md#api-and-job-runner).

## Run and bootstrap

Use [Local Compose](../../docs/LOCAL-COMPOSE.md) to run the API. The container image provides Uvicorn.

`app.main:create_app` is an ASGI factory. It reads and validates every
server-owned setting before it returns, so an invalid pepper, origin list or
cookie setting stops the process at startup. Interactive API docs and the
schema endpoint are off.

```sh
uv run --no-sync python -m app.cli bootstrap --username <name> --project-name <name> --generate-password
uv run --no-sync python -m app.cli set-password --username <name> --generate-password
uv run --no-sync python -m app.cli set-search --project-id <uuid> --enable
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
uses the runtime role, which cannot create accounts. Keep that role separate
from the schema owner, which applies migrations. `set-search` (also a host
command run as the schema owner) enables or disables the opt-in text search of
one project; `--disable` deletes that project's stored search text. See
[Read paths and search](app/read/README.md#prompt-and-response-search).
For settings see
[Runtime boundaries](app/core/README.md#dashboard-sessions).

### Accounts and projects

After `bootstrap`, the host administers further accounts with the same
schema-owner URL. There are no HTTP routes for this.

```sh
uv run --no-sync python -m app.cli create-project --name <name> --admin <username>
uv run --no-sync python -m app.cli add-user --username <name> --project-id <uuid> --role viewer
uv run --no-sync python -m app.cli set-role --username <name> --project-id <uuid> --role operator
uv run --no-sync python -m app.cli remove-member --username <name> --project-id <uuid>
uv run --no-sync python -m app.cli disable-user --username <name>
uv run --no-sync python -m app.cli enable-user --username <name>
uv run --no-sync python -m app.cli users
```

- `create-project` needs an existing, enabled account and prints the project ID.
- `add-user` creates the account and its membership in one transaction. It reads
  the password like `bootstrap`, and accepts `--generate-password`.
- `set-role` adds an existing account to a project or changes its role. Roles
  are read on every request, so a change applies to the next one.
- `disable-user` also ends every session of the account. `enable-user` does not
  restore them.
- `users` lists accounts, whether they are enabled and their project roles.

Removing, demoting or disabling the last enabled administrator of a project is
refused. Usernames are matched without regard to case.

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
  one abusive client can lock out everyone behind that proxy, except browsers
  that hold a [device cookie](app/core/README.md#dashboard-sessions) from an
  earlier sign-in.
- With `--forwarded-allow-ips=*`, or a list that includes untrusted senders,
  any client can forge `X-Forwarded-For` and pick its own address, which
  defeats the per-address limit. List only the proxy's IP, and have the proxy
  overwrite (not append to) the header. Never expose the app port directly.

## Operational notes

- The per-account lock (5 failures in 15 minutes by default) means anyone who
  knows a username can keep that account locked by failing on purpose. The
  per-address limit stops one source, which adds no more failures to any account
  while it is blocked, but not a distributed one. A browser that has signed in
  to the account before holds a device cookie and is not affected. A browser
  that never has is still subject to both shared budgets during an attack. To
  recover, an operator on the host runs `set-password` for the account: it
  replaces the password, ends its sessions and clears that account's lockout.
  Without it, a lockout ends on its own after
  `NOINXTRACE_LOGIN_LOCKOUT_SECONDS`.
- A browser whose own device budget is spent stays throttled until the lockout
  ends, also after `set-password`. Deleting the site's cookies makes it a new
  browser.
- `set-password` and `disable-user` do not revoke device cookies. An old one
  still selects its own login counter and grants no access. A copied cookie
  gives its holder that many further guesses per window against that one
  username, until it expires after 90 days or the pepper it was signed with is
  removed.
- Use `--generate-password` from a private, unrecorded terminal. Pipes and
  redirected output are refused. Store the password in a password manager at
  once, and if it was exposed, replace it with `set-password`.

## Datasets and evaluation

Dataset endpoints require schema revision `0008_datasets` and the
[runtime grants](app/db/README.md#runtime-grants). See the
[dataset contract](../../docs/CONTRACTS.md#dataset-revisions) for the API and
capture deletion behavior.

[Offline deterministic evaluators](app/evaluators/README.md) are available
as a Python library for authorized case values.

### Regression runs

The [evaluation run API and offline command](app/evaluation/README.md) require
schema revision `0010_eval_runs`, the evaluation [runtime grants](app/db/README.md#regression-runs)
and a project budget. Use [`set-budget`](../../docs/PROVIDERS.md#offline-evaluations)
with a zero limit for a new offline project. Run one queued run offline with
`python -m app.cli regress --project-id <uuid> --run-id <uuid>`.

### Model replay configuration

The dashboard already supports previewing and confirming a model replay
through the [replay API](app/api/v1/README.md#model-replay). The provider
allowlist is empty by default. Follow the [operator guide](../../docs/PROVIDERS.md)
to configure the file-backed key and approve replay or the
[model judge](app/evaluation/README.md#model-judge) with a project budget.
The schema owner's `uncertain-jobs` and `settle-job` commands inspect and settle
[held provider jobs](../../docs/PROVIDERS.md#uncertain-jobs).
