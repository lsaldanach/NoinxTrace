# NoinxTrace

**Self-hosted observability and regression testing for Python AI agents, built around PostgreSQL.**

[Roadmap](docs/ROADMAP.md) · [Architecture](docs/ARCHITECTURE.md) · [Browse issues](https://github.com/lsaldanach/NoinxTrace/issues) · [Contribute](CONTRIBUTING.md) · [Apache 2.0](LICENSE)

> **Development preview.** The local stack and Python SDK are available from this checkout. A package release is pending.

## Follow a failure from a trace to a test

Imagine a retrieval agent that returns invalid JSON after two successful tool calls. Which step failed? How much did it cost? Would a shorter prompt fix the problem on the next release?

1. **Inspect the trace.** Follow nested Python calls in a waterfall or graph. Separate elapsed time from work that ran in parallel.
2. **Explain the cost.** Compare reported tokens with versioned price estimates. Keep unknown usage visible.
3. **Replay one model call.** Review the exact content and destination, change the prompt or model, then compare the result with the original. Recorded tools stay inert.
4. **Keep the case.** Add a sanitized example to a versioned dataset and run it against a baseline during development.

## Intended deployment

```mermaid
flowchart LR
    Agent[Python agent] --> SDK[Bounded SDK queue]
    SDK -->|Batches| API[FastAPI]
    Browser[Browser] --> Web[Next.js]
    Web -->|Same origin| API
    API <--> DB[(PostgreSQL 16+)]
    API -. Approved replay or judge .-> Model[Configured model]
```

Run `make up` to build and start PostgreSQL, FastAPI and the dashboard locally.
See the [Compose guide](docs/LOCAL-COMPOSE.md) for prerequisites, first sign-in and
recovery.

## Run the offline trace demo

Start the local stack and create an administrator for the `Local traces` project
using the [Compose guide](docs/LOCAL-COMPOSE.md#first-administrator-and-secrets).
From the repository root, run the verified recipe used by `make seed`.

```sh
PYTHONPATH=packages/sdk python3 -B examples/02_async_agent_tools.py
```

Enter the local administrator username and password at the prompts. The password
input is hidden. The demo signs in on loopback, creates a five-minute ingest key for
`Local traces`, and requests revocation of the key and session on exit.
The model and tools use only synthetic data. A successful run confirms two traces
and ten acknowledged spans. Each run adds a fresh pair of traces.

In the [local dashboard](http://127.0.0.1:3000/traces), sign in and select
`Local traces`. Open the two newest demo traces. Each starts with `demo.agent`,
followed by `demo.lookup` with its child `demo.read_record`, a fake model span,
and `demo.validate`. The failure trace marks both `demo.validate` and `demo.agent`
as errors and shows the `DemoToolError` class. The model span shows masked input
and output. The SDK masks a synthetic token before sending. With the default
project settings, the API stores capture states without the text.

The seed recipe was exercised against a local FastAPI and PostgreSQL 16 instance.
The full Compose walkthrough remains unverified. Clean setup time has not been
measured yet.

## Start here

| If you want to… | Read |
| --- | --- |
| Pick a task or review dependencies | [Roadmap](docs/ROADMAP.md) and [milestones](https://github.com/lsaldanach/NoinxTrace/milestones) |
| Understand module boundaries | [Repository map](docs/STRUCTURE.md) and [architecture decisions](docs/ARCHITECTURE.md) |
| Integrate the SDK or API | [Proposed v1 contracts](docs/CONTRACTS.md) |
| Evaluate privacy and outbound calls | [Threat model](docs/THREAT-MODEL.md) and [security reporting](SECURITY.md) |
| Plan capacity, recovery and maintenance | [Operations and sustainability](docs/OPERATIONS.md) |
| Decide when and how to scale | [Scaling path](docs/SCALING.md) |
| Coordinate agents and contributors in parallel | [Agent workflow](docs/AGENT-WORKFLOW.md) |
| Understand project decisions and conduct | [Governance](GOVERNANCE.md) and [code of conduct](CODE_OF_CONDUCT.md) |

The SDK targets bounded overhead and best-effort delivery. A full queue can lose spans. Raw prompts and responses require explicit capture permission. See the [measurement plan](docs/OPERATIONS.md) before making performance claims.
