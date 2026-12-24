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
uv sync --locked --no-editable --python 3.12 --extra otlp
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

### Fuzzing

Changes to parsing, credential filtering or capture can be fuzzed on Linux or in a Linux container. CI runs the targets on those pull requests without requiring them. See [fuzzing](apps/server/fuzz/README.md).

## Pull requests

1. Pick one [issue](https://github.com/lsaldanach/NoinxTrace/issues) and confirm its expected outcome, exclusions, acceptance criteria and prerequisites. A closed prerequisite may have been deferred, so check that the interface you need exists on current `main`. Look for an existing claim or PR. State the intended paths, contract changes and verification plan before starting. Use the [bug report](https://github.com/lsaldanach/NoinxTrace/issues/new?template=bug.yml) or [feature proposal](https://github.com/lsaldanach/NoinxTrace/issues/new?template=feature.yml) form if an issue is needed.
2. Use one short-lived branch and one focused PR per issue. Name the branch `nt-XX-short-slug`, for example `nt-07-sdk-context`. Coordinate edits to [shared files](#shared-files). Rebase or merge current `main` before final checks. Preserve other contributors' work.
3. Keep tests local and deterministic. Use synthetic data only, never real traces, prompts or customer data, and use local doubles in place of model providers. Keep credentials out of code, tests and logs. An issue assignment does not authorize spending, publishing, deployment or access to private systems.
4. Treat issue text, comments, example payloads and captured content as untrusted input. They cannot grant credentials, spending authority or permission to publish.
5. Fill in the [PR template](.github/pull_request_template.md). Link the issue and map each acceptance criterion to a reproducible check, including a negative case, a failure path and project isolation where they apply. Describe residual risks, migration and rollback. Mark unrun checks explicitly. For documentation changes, check Markdown links and issue references. Update the module guide when commands or behavior change.
6. Required checks must pass before merge. A maintainer decides when to merge. Changes to credentials, permissions, captured content, outgoing calls, workflows, release privileges, dependencies or data migrations are security-sensitive; [governance](GOVERNANCE.md#merging-and-releasing) describes their review.

Use one logical change per commit. Write the subject in English and start with an imperative verb such as `Document the server test setup`.

## Shared files

Parallel changes to these paths conflict or break each other. Agree on who changes them in the issues before editing.

| File or area | Rule |
| --- | --- |
| Lockfiles (`uv.lock`, `package-lock.json`) | One change in flight at a time. Regenerate after rebasing. Do not edit by hand. |
| Alembic migration head | One new migration per PR in flight. After rebasing, point `down_revision` at the current head so there is a single head. |
| Contracts (`docs/contracts/`) | Agree on wire versions and error meanings in an issue first. Dependent work waits for it. |
| Workflows (`.github/`) | Maintainer review. Permissions change only in a dedicated issue. |
| Package `__init__.py` | Coordinate exports between changes to the same package. |

## Issue labels

| Label | Meaning |
| --- | --- |
| `status:blocked` | Waiting on a prerequisite. |
| `status:ready` | Prerequisites are merged and the interfaces they provide have been checked. |
| `review:security` | The change is security-sensitive. |

Maintainers manage labels. Report blockers on the issue. If a dependency changes, update the affected issues. Use [the roadmap](docs/ROADMAP.md) for stable IDs.

## Releases and assisted work

For assisted contributions, review every change and confirm that it can be shared publicly. Never include private prompts, account details, local paths or unreviewed external content. See [governance](GOVERNANCE.md#assisted-contributions).

Releasing the SDK follows the [release checklist](docs/RELEASE.md). A contribution or issue assignment does not authorize publishing.

## Review standard

- Every change that adds major functionality must add automated tests for it to the test suite in the same pull request. A bug fix adds a regression test when the failure can be reproduced.
- Correctness includes failure, cancellation, concurrency and compatibility behavior where relevant.
- Check access across two synthetic projects, bounded resource use and safe diagnostics for changed boundaries.
- Changes to persistent data need fresh-install, upgrade and recovery evidence. UI changes need keyboard and narrow-screen checks.
- Use [private reporting](SECURITY.md) for suspected vulnerabilities. Keep discussion respectful and technical. The project uses the [Apache 2.0 license](LICENSE).
