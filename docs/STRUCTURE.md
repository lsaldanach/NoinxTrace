# Repository map

Only documentation occupies these directories today. Paths in the tree below describe the intended layout. Each linked module identifies its responsibilities and a review checkpoint.

```text
NoinxTrace/
├── .github/
│   ├── ISSUE_TEMPLATE/
│   ├── pull_request_template.md
│   └── workflows/
│       ├── ci.yml
│       └── publish-pypi.yml
├── packages/sdk/
│   ├── noinxtrace/
│   │   ├── __init__.py
│   │   ├── context.py
│   │   ├── schemas.py
│   │   ├── exporter.py
│   │   └── wrappers/
│   ├── tests/
│   └── pyproject.toml
├── apps/
│   ├── server/
│   │   ├── app/
│   │   │   ├── core/
│   │   │   ├── db/
│   │   │   │   ├── models.py
│   │   │   │   └── migrations/
│   │   │   ├── api/v1/
│   │   │   │   ├── ingest.py
│   │   │   │   ├── traces.py
│   │   │   │   └── playground.py
│   │   │   └── evaluators/
│   │   ├── tests/
│   │   ├── alembic.ini
│   │   ├── pyproject.toml
│   │   └── Dockerfile
│   └── web/
│       ├── src/
│       │   ├── app/
│       │   └── components/
│       │       ├── TraceTimeline.tsx
│       │       ├── SpanInspector.tsx
│       │       ├── TraceGraph.tsx
│       │       └── PromptDiff.tsx
│       └── Dockerfile
├── docs/
├── examples/
│   ├── 01_basic_openai.py
│   ├── 02_async_agent_tools.py
│   └── 03_rag_pipeline.py
├── docker-compose.yml
├── Makefile
├── LICENSE
└── README.md
```

## Where to work

- [Python SDK](../packages/sdk/README.md) in `packages/sdk/`
- [Instrumentation](../packages/sdk/noinxtrace/README.md) in `packages/sdk/noinxtrace/`
- [Provider adapters](../packages/sdk/noinxtrace/wrappers/README.md) in `packages/sdk/noinxtrace/wrappers/`
- [SDK verification](../packages/sdk/tests/README.md) in `packages/sdk/tests/`
- [API and job runner](../apps/server/README.md) in `apps/server/`
- [Runtime boundaries](../apps/server/app/core/README.md) in `apps/server/app/core/`
- [Persistence](../apps/server/app/db/README.md) in `apps/server/app/db/`
- [Schema history](../apps/server/app/db/migrations/README.md) in `apps/server/app/db/migrations/`
- [HTTP boundary](../apps/server/app/api/v1/README.md) in `apps/server/app/api/v1/`
- [Evaluation engines](../apps/server/app/evaluators/README.md) in `apps/server/app/evaluators/`
- [Dashboard](../apps/web/README.md) in `apps/web/`
- [Routes](../apps/web/src/app/README.md) in `apps/web/src/app/`
- [Inspection views](../apps/web/src/components/README.md) in `apps/web/src/components/`
- [Examples](../examples/README.md) in `examples/`

## Ownership rules

- The SDK and web app depend on published HTTP contracts. Neither imports server internals.
- API handlers resolve permissions and validate requests. Services own transactions. Evaluators receive bounded data through a narrow interface.
- Reserve shared files, schema revisions and lockfiles in the issue before parallel work. Coordinate one migration head per merge.
- A future CI workflow will validate contributions. The separate release workflow requires explicit maintainer setup. No executable workflow belongs in the planning skeleton.
