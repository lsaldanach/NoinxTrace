# Repository map

The tree shows the intended layout. It includes planning documents, configuration and future paths. Each linked module describes its responsibilities and a review checkpoint.

```text
NoinxTrace/
├── .github/
│   ├── CODEOWNERS
│   ├── dependabot.yml
│   ├── ISSUE_TEMPLATE/
│   │   ├── agent-task.md
│   │   ├── bug.md
│   │   ├── config.yml
│   │   └── feature.md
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
│   ├── AGENT-WORKFLOW.md
│   ├── ARCHITECTURE.md
│   ├── CAPACITY.md
│   ├── CONTRACTS.md
│   ├── OPERATIONS.md
│   ├── RELEASE.md
│   ├── ROADMAP.md
│   ├── SCALING.md
│   ├── SECURITY-REVIEW.md
│   ├── STRUCTURE.md
│   ├── THREAT-MODEL.md
│   └── contracts/v1/
├── benchmarks/
├── examples/
│   ├── 01_basic_openai.py
│   ├── 02_async_agent_tools.py
│   ├── 03_rag_pipeline.py
│   └── _fakes.py
├── docker-compose.yml
├── Makefile
├── AGENTS.md
├── CHANGELOG.md
├── CODE_OF_CONDUCT.md
├── CONTRIBUTING.md
├── GOVERNANCE.md
├── LICENSE
├── README.md
├── SECURITY.md
└── SUPPORT.md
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
- [Evaluation runs](../apps/server/app/evaluation/README.md) in `apps/server/app/evaluation/`
- [Dashboard](../apps/web/README.md) in `apps/web/`
- [Routes](../apps/web/src/app/README.md) in `apps/web/src/app/`
- [Inspection views](../apps/web/src/components/README.md) in `apps/web/src/components/`
- [Examples](../examples/README.md) in `examples/`
- [Load harness](../benchmarks/README.md) in `benchmarks/`
- [Partitioning experiment](../benchmarks/partitioning/README.md) in `benchmarks/partitioning/`
- [SDK release](RELEASE.md) checks in `scripts/` and `.github/workflows/publish-pypi.yml`

## Ownership rules

- The SDK and web app depend on published HTTP contracts. Neither imports server internals.
- API handlers resolve permissions and validate requests. Services own transactions. Evaluators receive bounded data through a narrow interface.
- Reserve shared files, schema revisions and lockfiles in the issue before parallel work. Coordinate one migration head per merge.
- A future CI workflow will validate contributions. The separate release workflow requires explicit maintainer setup. No executable workflow belongs in the planning skeleton. `CODEOWNERS`, `dependabot.yml` and issue template settings are configuration.
