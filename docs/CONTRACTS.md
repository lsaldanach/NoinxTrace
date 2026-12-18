# Proposed v1 contracts

[Architecture](ARCHITECTURE.md) / [Threat model](THREAT-MODEL.md) / [Roadmap](ROADMAP.md)

This is the design baseline for shared fixtures. No endpoints exist yet. Freeze exact schemas and limit values in NT-01 before independent implementations rely on them.

## Python surface

| Operation | Expected behavior |
| --- | --- |
| `init()` | Configure endpoint, scoped key reference, capture policy and bounded exporter. Repeated initialization cannot duplicate exporters. |
| `@observe()` | Open or inherit scope, record a completed span for sync or async calls and restore the caller's context. |
| `log_event()` | Add a bounded, named event to the current scope. A missing scope drops the event with a diagnostic counter. |
| `flush()` and `shutdown()` | Return delivery diagnostics under a caller-supplied deadline. Never run a blocking drain on an ordinary observed call. |

## Ingestion

`POST /v1/ingest` accepts JSON with a major schema version, batch ID and a nonempty array of completed spans. Derive the project solely from the ingestion key. Use UUIDs for batch, trace, span and optional parent identifiers. A batch ID correlates delivery attempts. Span identity controls deduplication.

| Span fields | Rules |
| --- | --- |
| `trace_id`, `span_id`, `parent_span_id` | Stable across retries. Root has a null parent. Reject self-parenting. Never resolve another trace or project's parent. |
| `name`, `kind`, `status` | Bounded operation label, agent/model/tool/retrieval/custom kind, and success/error/cancelled status. |
| `started_at`, `duration_ns` | UTC timestamp and nonnegative bounded integer duration. Do not sum overlapping spans to estimate wall time. |
| `provider`, `model`, `usage` | Optional bounded identifiers and nonnegative input/output token counts. Absent means unknown. |
| `attributes`, `events`, `input`, `output`, `error` | Allowlisted JSON only. Track omitted, masked and truncated states. Default error capture keeps a safe class or code. |
| `capture_policy_version` | Explain the policy applied to this snapshot. The server may restrict it further. |

Bound body bytes before parsing, decoded bytes, nesting, spans, events, string sizes and time range. Disallow unsupported encodings. Reject privileged fields and unsupported major versions. Version additions require compatibility fixtures. Keep additive response fields optional for old clients.

**Atomic batch rule** — Validate every item, deduplicate within the batch and insert new spans under a project-scoped uniqueness constraint. Compare stable canonical content excluding transport metadata. Reject conflicting reuse of an ID with no partial write. Create trace shells as needed and update aggregates only for new rows in the same transaction. Lock affected trace rows in stable order. Missing parents remain unresolved. Mark graphs incomplete where necessary.

| Outcome | SDK behavior |
| --- | --- |
| 200 with batch ID, accepted and duplicate counts | Release acknowledged items only after the server commit |
| 400, 401, 403, 409, 413, 415 or 422 | Stop retrying the unchanged request. Count a safe reason. Suspend export on invalid credentials. |
| 429 or transient 5xx, timeout or response loss | Retry identical spans within the age and attempt budget. Respect bounded Retry-After, use jitter, then count loss. |
| Redirect or malformed success | Do not forward credentials. Record a protocol failure and stop within the delivery budget. |

Errors contain a stable code, safe field pointer if applicable and request ID. No raw input echoes.

## Read, replay and evaluation surface

| Route family | Contract |
| --- | --- |
| `GET /v1/traces` and `GET /v1/traces/{id}` | Authorize project, time range, status and model. Use bounded cursors for lists and spans. Restrict payload fields by policy. |
| `POST /v1/traces/search` | Body-only permitted text and structured filters. Apply scope before matching and snippets. Never log the body. |
| `GET /v1/metrics` | Return trace counts, elapsed latency, known tokens, unknown counts and estimated spend by currency and rate version. |
| `POST /v1/replay/preview` | Resolve one eligible model span and permitted edits. Return destination label, sanitized diff, cost ceiling and expiring confirmation bound to actor, scope and request digest. |
| `POST /v1/replay` and `GET /v1/replay/{id}` | Confirm unchanged preview with an idempotency key. Return 202 and a durable result handle. Never modify the original. |
| `POST /v1/datasets` and revision routes | Store approved cases as immutable revisions with lineage. Mutation creates a new revision. |
| `POST /v1/eval-runs` and `GET /v1/eval-runs/{id}` | Bind revision, candidate, baseline, evaluators and thresholds. Return a job handle and paged per-case results. |
| Session, key and deletion routes | Require the appropriate credential class and project role. Revoke on logout and recheck rights before deferred work. |

Use descending `(started_at, trace_id)` ordering for trace pages. Bind opaque cursors to scope and filters and recheck permissions for every page. Concurrent updates may change subsequent pages. A fresh query resets the view.

## Logical data model

| Relations | Integrity and lifecycle |
| --- | --- |
| projects, principals, memberships, sessions, ingest_keys | Project roles and expiration. Store only credential digests where applicable. |
| traces, spans | Unique project + trace and project + span. Composite project/trace reference on spans. Index project/time/ID and project/trace/start. |
| prices, usage_estimates | Effective interval, provider, model, token class, rate unit, version and currency. Preserve historical calculations. |
| datasets, dataset_revisions, cases | Immutable case set per revision with lineage and deletion policy. |
| jobs, reservations, replays | Unique project, actor, operation and idempotency key. Bind a payload digest, source, attempt state, lease and budget. |
| eval_runs, eval_results | Reference exact revisions. Unique run, case and evaluator version within project. |
| audit_events, deletion_markers | Minimal action metadata with finite retention. Prevent resurrection during retries and restore. |

All project relationships include the project key. A caller cannot supply trusted price, permission, job state or budget fields. Out-of-order spans must never be joined by span ID alone.

**Cost fixture** — For synthetic rates of 2 and 6 currency units per million input and output tokens, a call with 1,000 input and 500 output tokens costs 0.005 units. Duplicate delivery contributes zero additional cost. Use decimal arithmetic and round only for display. An unpriced call increments the unknown count. Never combine currencies.

## Durable work

1. Check actor, project, intent, current policy and spend ceiling. Atomically reserve funds and persist a queued job. Same key and digest returns the existing handle. A changed digest returns 409.
2. Claim a lease and recheck authorization before dispatch. Cancel queued work after revocation. Record dispatch intent before an outbound request. Disable hidden provider retries.
3. Complete once against the current lease version and settle actual usage. A pre-dispatch failure can release its reservation. An ambiguous dispatch holds the reservation in an unknown state pending reconciliation.
4. Evaluate every expected case as pass, fail, error or skipped. Report counts and the total expected denominator. Missing required results or infrastructure errors prevent a passing verdict. Freeze baseline selection and threshold rules per run. Keep probabilistic judge results separate by default.
