# NoinxTrace

[![CI](https://github.com/lsaldanach/NoinxTrace/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/lsaldanach/NoinxTrace/actions/workflows/ci.yml)
[![CodeQL](https://github.com/lsaldanach/NoinxTrace/actions/workflows/codeql.yml/badge.svg?branch=main)](https://github.com/lsaldanach/NoinxTrace/actions/workflows/codeql.yml)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/lsaldanach/NoinxTrace/badge)](https://scorecard.dev/viewer/?uri=github.com/lsaldanach/NoinxTrace)
[![Apache 2.0 license](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

NoinxTrace is a self-hosted tool for tracing Python agents and testing their
behavior across changes. It gives developers a dashboard for following model and
tool calls, investigating failures and turning selected cases into regression tests.

**Development preview.** Run the stack and SDK from a checkout. There is no
release or PyPI package yet.

![NoinxTrace dashboard showing a trace waterfall and span details](docs/assets/dashboard-trace.png)

## Quick start

On Linux or WSL 2, with Docker and the [local prerequisites](docs/GETTING-STARTED.md#1-start-the-stack):

```sh
git clone https://github.com/lsaldanach/NoinxTrace.git
cd NoinxTrace
make up
export NOINXTRACE_UID="$(id -u)" NOINXTRACE_GID="$(id -g)"
docker compose run --rm -it --no-deps migrate python -m app.cli bootstrap --username local-admin --project-name 'Local traces'
make key
```

Enter the administrator password at the hidden prompts. The
[getting-started guide](docs/GETTING-STARTED.md) shows how to install the SDK,
send your first trace and find it in the dashboard.

## Python SDK

Run this from the checkout after installing the SDK and creating the key with
`make key`.

```python
from pathlib import Path
from noinxtrace import BatchExporter, HttpTransport, init, log_event, observe, shutdown

key = Path(".compose-secrets/ingest.key").read_text(encoding="ascii").strip()
init(BatchExporter(HttpTransport("http://127.0.0.1:8000/v1/ingest", key)))

@observe()
def run_agent():
    log_event("lookup.finished")
    return "synthetic result"

try:
    run_agent()
finally:
    print(shutdown())
```

## Features

- Inspect nested calls, errors and parallel work in a trace waterfall and graph.
- Review known and unknown usage, and cost estimates where prices are available.
- Replay one model call with explicit confirmation and a configured provider.
- Compare results against versioned datasets and run deterministic regression
  checks. A configured model judge can also review individual cases.

## Privacy and security defaults

- The Compose dashboard and API bind to loopback. PostgreSQL has no published port.
- Ingest keys are scoped to one project. Dashboard reads use a separate session
  and project membership.
- The SDK defaults to metadata-only capture. Plaintext prompt and response
  storage requires SDK capture and a project opt-in.
- The SDK masks common credential patterns before export when text capture is
  enabled. This lowers risk and is not a guarantee. Enable capture only for
  approved content.
- Replay and model judging need explicit server configuration and project
  permissions. The local setup can collect traces without a provider.

## How it fits together

```mermaid
flowchart LR
    Agent[Python agent] --> SDK[SDK batch exporter]
    SDK -->|Project ingest key| API[FastAPI]
    Browser[Browser] --> Web[Dashboard]
    Web -->|Same-origin session| API
    API <--> DB[(PostgreSQL)]
```

## Known limits

The SDK delivers spans on a best-effort basis. A full queue or early exit can
lose spans. The OpenAI wrapper instruments Chat Completions `create`, including
streaming, within the [supported adapter surface](packages/sdk/noinxtrace/wrappers/README.md#openai).
The loopback setup is for development. See [operations](docs/OPERATIONS.md) for
measured capacity and recovery.

## Seed two synthetic projects

See the [seed walkthrough](examples/README.md#seed-two-synthetic-projects)
to load fixed traces into two projects and check their isolation.

## Documentation

Browse the [documentation index](docs/README.md) for all guides and references.

| Goal | Guides |
| --- | --- |
| Use | [Getting started](docs/GETTING-STARTED.md), [Python SDK](packages/sdk/README.md) |
| Operate | [Local Compose](docs/LOCAL-COMPOSE.md), [operations and recovery](docs/OPERATIONS.md) |
| Contribute | [Contributing](CONTRIBUTING.md), [repository map](docs/STRUCTURE.md) |
