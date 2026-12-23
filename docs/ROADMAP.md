# Delivery roadmap

[Project](../README.md) · [Milestones](https://github.com/lsaldanach/NoinxTrace/milestones) · [Ready queue](https://github.com/lsaldanach/NoinxTrace/issues?q=is%3Aissue%20is%3Aopen%20label%3Astatus%3Aready)

**Phase** — Foundations are partly merged. Development proceeds issue by issue.

## How to sequence work

- The current parallel ready set is NT-04, NT-05, NT-07, NT-08, NT-45 and NT-46.
- NT-07 and NT-08 must own separate SDK files and coordinate shared exports and the SDK lockfile. See the [agent workflow](AGENT-WORKFLOW.md#parallelism-table).
- Merge NT-45 before NT-08 and NT-09 rely on the reserved-key rules.
- The first product checkpoint is NT-15. Track cost, search and job work independently. Serialize changes to the migration head and shared API contracts.
- Run deterministic evaluations before enabling any optional judge. NT-27 is optional. If included in a release, extend NT-32 to cover its provider and budget boundary before sign-off.
- Priorities describe importance within the plan. P0 protects the first safe trace or a security gate, P1 covers core functionality and release work, P2 is optional. Dependencies govern order even for P0.
- GitHub issues hold acceptance tests and live state. The tables record initial prerequisites by stable ID. See the [task handoff](../AGENTS.md) for shared files and ownership. Use the [contribution guide](../CONTRIBUTING.md) for handoff and review.

## First end-to-end checkpoint

The first walkthrough joins two paths. The SDK must export a bounded batch. The local stack must ingest it, authorize the user and display the same trace. NT-15 verifies both paths with no provider account.

```mermaid
flowchart TD
    A["01 · Contract"] --> D["05 · Schema"]
    B["02 · Python"] --> D
    A --> F["07 + 08 · Context and capture"]
    B --> F
    O["45 · Contract alignment"] --> F
    F --> G["10 · Exporter"]
    D --> P["35 · Ingest keys"]
    P --> H["06 · Access"]
    H --> I["09 · Ingestion"]
    I --> J["11 · Read API"]
    C["03 · Dashboard shell"] --> K["12 · Explorer"]
    J --> K
    B --> E["04 · CI"]
    C --> E
    E --> M["14 · Compose"]
    K --> M
    K --> L["13 · Inspector"]
    G --> N["15 · Offline demo"]
    M --> N
    L --> N
```

The diagram groups related work and omits redundant paths. The tables list all direct dependencies.

## M0 · Foundations

Agree on the wire format, ownership and verification environment. Exit with versioned synthetic fixtures and reproducible checks.

| Work item | Area | Priority | Requires |
| --- | --- | --- | --- |
| [NT-01](https://github.com/lsaldanach/NoinxTrace/issues/1) Specify v1 span, batch and error contracts | design | P0 | Ready · Done |
| [NT-02](https://github.com/lsaldanach/NoinxTrace/issues/2) Bootstrap independent Python workspaces and quality checks | ops | P0 | Ready · Done |
| [NT-03](https://github.com/lsaldanach/NoinxTrace/issues/3) Establish the accessible Next.js dashboard shell | web | P0 | Ready · Done |
| [NT-04](https://github.com/lsaldanach/NoinxTrace/issues/4) Validate pull requests without deployment privileges | ops | P0 | NT-02, NT-03 |
| [NT-34](https://github.com/lsaldanach/NoinxTrace/issues/41) Harden the public repository and supply chain checks | ops | P0 | NT-04 |
| [NT-45](https://github.com/lsaldanach/NoinxTrace/issues/52) Close gaps between the v1 contract text, schemas and verifier | design | P0 | Ready |
| [NT-46](https://github.com/lsaldanach/NoinxTrace/issues/53) Harden dashboard response headers and fix shell search | web | P1 | Ready |

## M1 · Trace end to end

Follow a synthetic Python request through a bounded exporter into PostgreSQL and inspect it in a local dashboard.

| Work item | Area | Priority | Requires |
| --- | --- | --- | --- |
| [NT-05](https://github.com/lsaldanach/NoinxTrace/issues/5) Create the project-scoped trace schema and Alembic baseline | data | P0 | NT-01, NT-02 |
| [NT-06](https://github.com/lsaldanach/NoinxTrace/issues/6) Separate ingest credentials from dashboard sessions | server | P0 | NT-05, NT-35 |
| [NT-07](https://github.com/lsaldanach/NoinxTrace/issues/7) Preserve nested trace context across Python execution modes | sdk | P0 | NT-01, NT-02 |
| [NT-08](https://github.com/lsaldanach/NoinxTrace/issues/8) Bound and sanitize telemetry before it enters memory queues | sdk | P0 | NT-01, NT-02 |
| [NT-09](https://github.com/lsaldanach/NoinxTrace/issues/9) Commit idempotent span batches at POST /v1/ingest | server | P0 | NT-05, NT-06 |
| [NT-10](https://github.com/lsaldanach/NoinxTrace/issues/10) Export bounded batches away from the application thread | sdk | P0 | NT-07, NT-08 |
| [NT-11](https://github.com/lsaldanach/NoinxTrace/issues/11) Expose trace list, detail and structured filters | server | P0 | NT-09 |
| [NT-12](https://github.com/lsaldanach/NoinxTrace/issues/12) Connect sign-in and trace explorer to the scoped API | web | P0 | NT-03, NT-06, NT-11 |
| [NT-13](https://github.com/lsaldanach/NoinxTrace/issues/13) Render a waterfall and safe span inspector | web | P0 | NT-12 |
| [NT-14](https://github.com/lsaldanach/NoinxTrace/issues/14) Start the local stack with one Docker Compose command | ops | P0 | NT-04, NT-09, NT-12 |
| [NT-15](https://github.com/lsaldanach/NoinxTrace/issues/15) Prove the first complete trace with an offline demo | ops | P0 | NT-10, NT-13, NT-14 |
| [NT-35](https://github.com/lsaldanach/NoinxTrace/issues/42) Format, hash and rotate ingest keys safely | server | P0 | NT-05 |
| [NT-36](https://github.com/lsaldanach/NoinxTrace/issues/43) Expose service health, readiness and operational metrics without payloads | server | P1 | NT-09 |
| [NT-37](https://github.com/lsaldanach/NoinxTrace/issues/44) Record an SDK delivery diagnostics API and loss counters | sdk | P1 | NT-10 |
| [NT-44](https://github.com/lsaldanach/NoinxTrace/issues/51) Ship runnable examples and a synthetic seed | ops | P1 | NT-15 |

## M2 · Inspect and replay

Explain token spend, inspect provider traces and compare an explicitly authorized replay with the original.

| Work item | Area | Priority | Requires |
| --- | --- | --- | --- |
| [NT-16](https://github.com/lsaldanach/NoinxTrace/issues/16) Instrument OpenAI calls through an optional adapter | sdk | P1 | NT-10 |
| [NT-17](https://github.com/lsaldanach/NoinxTrace/issues/17) Add Anthropic and Ollama adapter parity | sdk | P1 | NT-16 |
| [NT-18](https://github.com/lsaldanach/NoinxTrace/issues/18) Calculate versioned token costs and trace metrics | data | P1 | NT-11, NT-16 |
| [NT-19](https://github.com/lsaldanach/NoinxTrace/issues/19) Map dependencies and explain trace costs | web | P1 | NT-13, NT-18 |
| [NT-20](https://github.com/lsaldanach/NoinxTrace/issues/20) Index permitted prompt and response search | data | P1 | NT-11 |
| [NT-21](https://github.com/lsaldanach/NoinxTrace/issues/21) Persist bounded jobs and reconcile uncertain outcomes | server | P0 | NT-06, NT-09 |
| [NT-22](https://github.com/lsaldanach/NoinxTrace/issues/22) Authorize a single edited model replay | replay | P1 | NT-21, NT-11, NT-18 |
| [NT-23](https://github.com/lsaldanach/NoinxTrace/issues/23) Compare edited prompts and replay results side by side | web | P1 | NT-13, NT-22 |
| [NT-38](https://github.com/lsaldanach/NoinxTrace/issues/45) Accept OpenTelemetry GenAI spans through an optional OTLP adapter | server | P2 | NT-09 |
| [NT-39](https://github.com/lsaldanach/NoinxTrace/issues/46) Integrate LangGraph/LangChain and LiteLLM through optional callbacks | sdk | P2 | NT-16 |

## M3 · Regression evaluations

Run repeatable local checks on fixed datasets, compare baselines and optionally request a bounded model judgment.

| Work item | Area | Priority | Requires |
| --- | --- | --- | --- |
| [NT-24](https://github.com/lsaldanach/NoinxTrace/issues/24) Version project datasets and synthetic RAG cases | evals | P1 | NT-11 |
| [NT-25](https://github.com/lsaldanach/NoinxTrace/issues/25) Score exact match, JSON validity and bounded regex | evals | P1 | NT-24 |
| [NT-26](https://github.com/lsaldanach/NoinxTrace/issues/26) Run regression suites and compare versioned baselines | evals | P1 | NT-21, NT-25 |
| [NT-27](https://github.com/lsaldanach/NoinxTrace/issues/27) Offer an opt-in model judge with a cost ceiling | evals | P2 | NT-22, NT-26 |
| [NT-28](https://github.com/lsaldanach/NoinxTrace/issues/28) Review evaluation failures by case and baseline | web | P1 | NT-12, NT-26 |

## M4 · Release readiness

Demonstrate isolation, retention, recovery, measured capacity and a reviewable SDK release process. No automatic launch.

| Work item | Area | Priority | Requires |
| --- | --- | --- | --- |
| [NT-29](https://github.com/lsaldanach/NoinxTrace/issues/29) Enforce retention and deletion across derived data | data | P0 | NT-20, NT-22, NT-26 |
| [NT-30](https://github.com/lsaldanach/NoinxTrace/issues/30) Rehearse upgrades, backup and isolated recovery | ops | P0 | NT-14, NT-29 |
| [NT-31](https://github.com/lsaldanach/NoinxTrace/issues/31) Benchmark overhead, saturation and recovery | ops | P1 | NT-15, NT-18, NT-26 |
| [NT-32](https://github.com/lsaldanach/NoinxTrace/issues/32) Review trust boundaries against the integrated release candidate | server | P0 | NT-15, NT-17, NT-19, NT-23, NT-28, NT-29, NT-30 |
| [NT-33](https://github.com/lsaldanach/NoinxTrace/issues/33) Prepare a protected SDK release and support policy | ops | P1 | NT-04, NT-31, NT-32 |
| [NT-40](https://github.com/lsaldanach/NoinxTrace/issues/47) Prove API correctness with multiple replicas and a separate runner | server | P1 | NT-14, NT-21 |
| [NT-41](https://github.com/lsaldanach/NoinxTrace/issues/48) Decide time partitioning for spans with measured evidence | data | P2 | NT-31 |
| [NT-42](https://github.com/lsaldanach/NoinxTrace/issues/49) Encrypt captured content at rest with an operator-held key | data | P2 | NT-29 |
| [NT-43](https://github.com/lsaldanach/NoinxTrace/issues/50) Write the operator security hardening guide | ops | P1 | NT-14 |

## Release decision

A maintainer reviews the integrated candidate against the [threat model](THREAT-MODEL.md), [operating evidence](OPERATIONS.md), migration rehearsal and compatibility matrix. Record blockers and residual risks with owners. Release requires a separate decision after the dry run. The SDK steps are in the [release checklist](RELEASE.md).

NT-34 and NT-43 are part of the release security gate.

Deferred until justified by usage and evidence are managed hosting, multi-region replication, additional mandatory infrastructure, distributed agent execution and full tool replay.
