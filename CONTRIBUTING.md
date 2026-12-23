# Contributing to NoinxTrace

Run NoinxTrace from a checkout. Follow [Getting started](docs/GETTING-STARTED.md) for the complete stack and a first synthetic trace.

## Requirements

- CPython 3.12 for the server and Python 3.10 or later for the base SDK. CI tests the SDK on 3.10 and 3.13. The optional LangChain and LiteLLM integrations require 3.11 or later.
- [uv](https://docs.astral.sh/uv/getting-started/installation/) 0.14.0 for the independent Python lockfiles and environments.
- Node.js and npm, with Node pinned by [`.nvmrc`](apps/web/.nvmrc).
- Docker Engine 28 or later for disposable PostgreSQL 16. The [local stack](docs/LOCAL-COMPOSE.md) also needs Docker Compose v2 and Make.

## Run the CI checks locally

The commands below use a POSIX shell. Start each block from the repository root. [CI](.github/workflows/ci.yml) runs Ruff lint and format checks for Python, and a TypeScript check for the dashboard.

### Python SDK

```sh
cd packages/sdk
uv sync --locked --no-editable --python 3.10
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync pytest
RUNNER_TEMP="$(mktemp -d)"
uv build --out-dir "$RUNNER_TEMP/dist"
python3 -B ../../scripts/check_distribution.py "$RUNNER_TEMP/dist"
```

Repeat with `--python 3.13` to cover both CI versions. See the [SDK guide](packages/sdk/README.md) for instrumentation and runtime-only checks.

### API and job runner

```sh
cd apps/server
uv sync --locked --no-editable --python 3.12
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
```

For the full test suite, start a fresh, disposable PostgreSQL 16 container on a trusted development machine. This instance uses passwordless test authentication and binds its published port to loopback. Use it only for synthetic tests. Wait for `pg_isready` to report that the server is accepting connections before running pytest.

```sh
docker run --rm -d --name noinxtrace-test-db -p 127.0.0.1:55432:5432 \
  -e POSTGRES_HOST_AUTH_METHOD=trust postgres:16
docker exec noinxtrace-test-db pg_isready -h 127.0.0.1 -U postgres
export NOINXTRACE_TEST_DATABASE_URL=postgresql+asyncpg://postgres@127.0.0.1:55432/postgres
uv run --no-sync pytest
unset NOINXTRACE_TEST_DATABASE_URL
docker stop noinxtrace-test-db
```

The fixture requires a loopback `postgresql+asyncpg` URL without query options and creates and drops databases. With `NOINXTRACE_TEST_DATABASE_URL` unset, database tests skip. See the [server guide](apps/server/README.md) for running the API.

### Dashboard

Select Node from `.nvmrc` before installing dependencies. Set `CHROME_PATH` to an installed Chromium browser if the browser tests cannot find it. Those tests skip when no browser is found.

```sh
cd apps/web
export NEXT_TELEMETRY_DISABLED=1
npm ci --ignore-scripts
npm run lint --if-present
npm run typecheck
(
  export NOINXTRACE_DATABASE_URL=SYNTHETIC-BUILD-MARKER-database
  export NOINXTRACE_INGEST_KEY_PEPPER=SYNTHETIC-BUILD-MARKER-pepper
  export NOINXTRACE_REPLAY_OPENAI_API_KEY=SYNTHETIC-BUILD-MARKER-provider
  npm run build
)
npm test --if-present
```

The build uses synthetic marker strings so the tests can detect accidental exposure in browser assets. The workspace currently has no lint script. See the [dashboard guide](apps/web/README.md) to run it locally.

### Contracts and scripts

Run from the repository root with Python 3.10 or later. Both suites use the standard library.

```sh
python -B -m unittest discover -s docs/contracts -v
python -B -m unittest discover -s scripts -v
```

See the [v1 contracts](docs/CONTRACTS.md) and [scripts guide](scripts/README.md) for their scope.

## Pull requests

1. Pick one [issue](https://github.com/lsaldanach/NoinxTrace/issues) and confirm its prerequisites. Look for an existing claim or PR. State the intended paths, contract changes and verification plan before starting. Use the [bug report](https://github.com/lsaldanach/NoinxTrace/issues/new?template=bug.yml) or [feature proposal](https://github.com/lsaldanach/NoinxTrace/issues/new?template=feature.yml) form if an issue is needed.
2. Use one short-lived branch and one focused PR per issue. Coordinate edits to shared schemas, lockfiles, migrations and workflow files. Rebase or merge current `main` before final checks. Preserve other contributors' work.
3. Keep tests local and deterministic. Use synthetic examples and fake providers. A task assignment does not authorize spending, publishing, deployment or access to private systems.
4. Fill in the [PR template](.github/pull_request_template.md). Link the issue, map each acceptance criterion to evidence and describe residual risks, migration and rollback. Mark unrun checks explicitly. Update the module guide when commands or behavior change.
5. Request independent review for credentials, permissions, captured content, outgoing calls, release privileges and data migrations. Authors should not approve their own sensitive changes. A maintainer decides when to merge.

Use one logical change per commit. Write the subject in English and start with an imperative verb such as `Document the server test setup`.

## Parallel work

See the [agent workflow](docs/AGENT-WORKFLOW.md) for coordination and [governance](GOVERNANCE.md) for project roles.

The coordinator verifies blockers, allocates one owner per issue and records shared-file ownership. After a prerequisite merges, check its actual contract and tests before changing dependent labels. If a dependency changes, pause affected tasks and update both issues. Use [the roadmap](docs/ROADMAP.md) for stable IDs.

For assisted contributions, review every change and confirm that it can be shared publicly. Never include private prompts, account details, local paths or unreviewed external content.

Releasing the SDK follows the [release checklist](docs/RELEASE.md). A contribution or task assignment does not authorize publishing.

## Review standard

- Correctness includes failure, cancellation, concurrency and compatibility behavior where relevant.
- Check access across two synthetic projects, bounded resource use and safe diagnostics for changed boundaries.
- Changes to persistent data need fresh-install, upgrade and recovery evidence. UI changes need keyboard and narrow-screen checks.
- Use [private reporting](SECURITY.md) for suspected vulnerabilities. Keep discussion respectful and technical. The project uses the [Apache 2.0 license](LICENSE).
