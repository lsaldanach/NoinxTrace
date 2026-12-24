# Repository map

Start with the [documentation index](README.md) or the module guide for the area you are changing.

```text
NoinxTrace/
├── .github/                           GitHub checks and contribution settings
│   ├── CODEOWNERS                     Default and sensitive-path review ownership
│   ├── ISSUE_TEMPLATE/                Bug and feature forms, task template and contact links
│   └── workflows/                     CI, security, fuzzing and SDK publishing
├── packages/sdk/                      Python SDK workspace and lockfile
│   ├── noinxtrace/                    Context, capture, schemas and export
│   │   ├── wrappers/                  OpenAI, Anthropic and Ollama adapters
│   │   └── integrations/              LangChain and LiteLLM callbacks
│   ├── fuzz/                          Fuzzing harness for capture filtering
│   └── tests/                         SDK unit tests and provider doubles
├── apps/                              Server and dashboard workspaces
│   ├── server/                        FastAPI, PostgreSQL and job execution
│   │   ├── app/                       Server package and CLI
│   │   │   ├── main.py                Application factory and route wiring
│   │   │   ├── api/v1/                Versioned routes and OTLP handler
│   │   │   ├── core/                  Settings, credentials, session and permissions
│   │   │   ├── db/                    Models, connection pooling and admission
│   │   │   │   └── migrations/        Alembic environment and schema revisions
│   │   │   ├── ingest/                Batch validation, quotas and storage
│   │   │   ├── read/                  Scoped queries, metrics and search
│   │   │   ├── jobs/                  Durable claims, budgets and settlement
│   │   │   ├── evaluation/            Regression runs and workers
│   │   │   └── evaluators/            Deterministic checks and optional model judge
│   │   ├── fuzz/                      Fuzzing harnesses for untrusted input
│   │   └── tests/                     Server tests, with PostgreSQL tests under db/
│   └── web/                           Next.js dashboard workspace
│       ├── src/                       Dashboard implementation
│       │   ├── app/traces/            Trace explorer, replay and evaluation routes
│       │   ├── components/            Waterfall, graph, span inspector and shared UI
│       │   └── lib/                   API clients and presentation helpers
│       └── tests/                     API client, built asset and browser tests
├── compose/                           Database role setup and replica entry point
├── docs/                              User, operator and contributor guides
│   ├── README.md                      Documentation index by audience
│   ├── CONTRACTS.md                   Wire and API contract reference
│   └── contracts/                    Versioned schemas, fixtures and verifier
├── benchmarks/                        Synthetic load and storage experiments
├── examples/                          Offline SDK examples and seed walkthrough
├── scripts/                           Local setup, verification and project utilities
├── docker-compose.yml                Default local stack
├── Makefile                           Local stack commands
├── CONTRIBUTING.md                    Setup, CI commands and pull request review
└── SECURITY.md                        Scope and private vulnerability reporting
```

## Where to work

- [Python SDK](../packages/sdk/README.md), [instrumentation](../packages/sdk/noinxtrace/README.md), [provider adapters](../packages/sdk/noinxtrace/wrappers/README.md) and [SDK tests](../packages/sdk/tests/README.md).
- [Fuzzing harnesses](../apps/server/fuzz/README.md) for the server and the SDK.
- [API and job runner](../apps/server/README.md), [runtime boundaries](../apps/server/app/core/README.md), [persistence](../apps/server/app/db/README.md) and [schema history](../apps/server/app/db/migrations/README.md).
- [HTTP boundary](../apps/server/app/api/v1/README.md), [read paths](../apps/server/app/read/README.md), [durable jobs](../apps/server/app/jobs/README.md), [evaluation engines](../apps/server/app/evaluators/README.md) and [evaluation runs](../apps/server/app/evaluation/README.md).
- [Dashboard](../apps/web/README.md), [routes](../apps/web/src/app/README.md) and [components](../apps/web/src/components/README.md).
- [Examples](../examples/README.md), [load harness](../benchmarks/README.md), [partitioning experiment](../benchmarks/partitioning/README.md) and [SDK release checks](RELEASE.md).

## Ownership rules

- The SDK and dashboard use the documented HTTP contracts and stay independent of server internals.
- API handlers resolve permissions and validate requests. Domain services own data operations and their transaction boundaries. Evaluators receive bounded data through a narrow interface.
- Reserve shared contracts, exports, schema revisions and lockfiles before parallel work. Keep one Alembic head. Follow the [shared-file rules](../CONTRIBUTING.md#shared-files).
- [CODEOWNERS](../.github/CODEOWNERS) assigns review ownership. Follow [governance](../GOVERNANCE.md#merging-and-releasing) for independent review of sensitive changes and maintainer approval of releases.
