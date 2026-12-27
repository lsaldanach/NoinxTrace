# NoinxTrace contracts

[Architecture](ARCHITECTURE.md) / [Threat model](THREAT-MODEL.md) / [Roadmap](ROADMAP.md)

The SDK and API implement the v1 ingestion contract. The executable artifacts under [docs/contracts/v1](contracts/v1/) are versioned separately from the package and the HTTP routes. The sections below also summarize the SDK and the implemented read, replay and evaluation routes. See the [API module guide](../apps/server/app/api/v1/README.md) for route and authentication details.

| Artifact | Purpose |
| --- | --- |
| [Span schema](contracts/v1/span.schema.json) | Completed span, capture states and event shape |
| [Batch schema](contracts/v1/batch.schema.json) | Ingestion envelope with integer `schema_version: 1` |
| [Acknowledgement schema](contracts/v1/ack.schema.json) | Committed batch ID and counts |
| [Error schema](contracts/v1/error.schema.json) | Stable codes, opaque request ID and optional safe pointer |
| [Fixture outcomes](contracts/v1/fixtures/cases.json) | Ordered requests with exact status codes and response bodies |

From the repository root, run `python -B -m unittest discover -s docs/contracts -v` with Python 3.10 or later. The offline verifier exercises the schemas, additional wire rules and a synthetic in-memory model of batch outcomes. Consumers can load the Draft 2020-12 schemas with local references resolved relative to each schema file. Shape validation covers only the decoded JSON values. The wire and semantic checks described below are also required.

## Python surface

| Operation | Expected behavior |
| --- | --- |
| `init(sink)` | Select the sink for new traces. Configure the endpoint and scoped key on the transport, and capture policy at instrumentation. Shut down an existing batch exporter before replacing it. |
| `@observe()` | Open or inherit scope, record a completed span for sync or async calls and restore the caller's context. |
| `log_event()` | Add a bounded, named event to the current scope. A missing scope drops the event with a diagnostic counter. |
| `flush()` and `shutdown()` | Return delivery diagnostics under a caller-supplied deadline. Never run a blocking drain on an ordinary observed call. |

## Ingestion

`POST /v1/ingest` accepts a batch of completed spans. Derive the project solely from the ingestion key. Batch, trace, span and non-null parent identifiers are lowercase, hyphenated UUID strings. A batch ID correlates delivery attempts. The span ID controls deduplication within the authenticated project.

### Representation and validation

- Accept UTF-8 JSON with `Content-Type: application/json` and at most one parameter, `charset=utf-8`. The media type, charset parameter name and charset value are case-insensitive. The charset value may be quoted. Accept absent, empty or case-insensitive `identity` as `Content-Encoding`. Space and horizontal tab are permitted around the media type, parameter separators and content encoding.
- Cap the request body at 1 MiB (1,048,576 bytes) while reading it. Cap nesting at 16 JSON objects or arrays along any path, counting the batch object as depth 1. Bound nesting before recursive decoding. After decoding, cap the sum of UTF-8 bytes in object member names and string values at 512 KiB (524,288 bytes), counting each occurrence.
- Reject invalid UTF-8, malformed JSON, duplicate member names after decoding escapes and non-JSON tokens such as `NaN`. Reject decoded strings containing U+0000 or unpaired surrogates. The decoded form must be representable as PostgreSQL JSONB and as Unicode text in consumers.
- Fields declared as integers use integer JSON tokens. All numbers are finite and within ±9,007,199,254,740,991. Treat fractional telemetry values as IEEE 754 binary64. Use 1 to 100 span entries per batch, up to 32 events per span, 32 members per telemetry object and 64 elements per telemetry array. The schemas bound names and strings by Unicode code points.
- Reject unknown properties on the request envelope, spans and other protocol records. Apply a reserved-key denylist to every object in span attributes, event attributes and captured `input` and `output` values, including objects in arrays. Apply Unicode case folding and remove underscores and hyphens before matching. Reject keys whose normalized form starts with `project`, `tenant`, `principal`, `actor`, `permission`, `price`, `cost`, `budget` or `job`, and reject the exact normalized key `isadmin`. Use telemetry values only as captured content. Derive identity, access, pricing and job state separately on the server.
- Dispatch on `schema_version` after bounded decoding and before applying span rules. Reject every unrecognized major. Keep v1 request shapes stable and add compatibility fixtures for extensions. Allow readers to ignore additive response fields. The ingestion response contract is selected by `/v1/ingest`.

### Span fields

| Span fields | Rules |
| --- | --- |
| `trace_id`, `span_id`, `parent_span_id` | Required and stable across retries. Send a null parent for a root span. Reject self-parenting. Resolve a parent only within the same project and trace. |
| `name`, `kind`, `status` | Required operation label of 1–128 code points, kind from `agent`, `model`, `tool`, `retrieval`, `custom`, and status from `success`, `error`, `cancelled`. |
| `started_at`, `duration_ns` | Required UTC wall-clock start as `YYYY-MM-DDTHH:MM:SS.ffffffZ`, with a valid Gregorian calendar date in 2000–2099 and seconds in 00–59. The server also rejects a start more than 24 hours ahead of its own clock. Record elapsed monotonic nanoseconds from 0 through 86,400,000,000,000. Overlapping spans can share elapsed time. |
| `provider`, `model`, `usage` | Optional provider and model labels limited to 64 and 128 code points respectively. Optional `input_tokens` and `output_tokens` each range from 0 through 2,147,483,647. Absent means unknown. |
| `attributes` | Optional telemetry object subject to the reserved-key denylist. Keys span 1–64 code points and string values span up to 4,096 code points at any depth. |
| `events` | Optional ordered list. Each event has a required name and integer `offset_ns` measured on the span's monotonic clock, plus optional attributes. Bounds are 0 through the span duration inclusive. The offsets must be nondecreasing. Preserve original array order at equal offsets. |
| `input`, `output` | Optional capture envelopes. `captured` and `truncated` require a `value` (which can be JSON null). Each string value, including strings nested in a captured array or object, has the same 4,096-code-point limit as attribute strings. The batch-wide decoded text limit also applies. `omitted` and `masked` carry only the state. A missing envelope means capture was not reported. |
| `error` | Optional object with at least one of `class` or `code`. Use safe identifiers and exclude raw exception messages and stack traces. |
| `capture_policy_version` | Required integer from 1 through 65,535 identifying the capture policy applied by the producer. The server may restrict the snapshot further. |

Control characters U+0000 through U+001F and U+007F are forbidden in span `name`, `provider`, `model` and event names. The `started_at` schema pattern checks component ranges. Validate the Gregorian date separately.

The clock bound is a server rule that the JSON schemas and the offline reference verifier do not express, because its result depends on when a batch arrives. It applies to native and OTLP ingestion. A span more than 24 hours ahead returns `422 invalid_batch` with the pointer `/spans/N/started_at`, and nothing in its batch is stored. There is no matching bound for past starts.

Preserve trace links when spans arrive in any order. Missing parents may arrive later. If a link is missing, cyclic or to another scope, show the graph as incomplete and avoid recursive expansion. Use `started_at` and span ID to break ordering ties when displaying completed spans. Event order comes from the original array.

### Atomic batch outcomes

Validate the whole batch before comparing or writing spans. Deduplicate by `(project, span_id)` within the batch and against committed spans. Compare the full validated submitted span. Ignore JSON object member order and transport metadata such as the batch ID. Preserve string contents, array order, booleans and omission of optional fields. Numerically equal values compare equal, including signed zero. A changed trace ID or payload is a conflict even if the batch ID changes. Reject conflicts with no partial write. Insert new spans under a project-scoped uniqueness constraint, create trace shells as needed and update aggregates only for new rows in the same transaction. Lock affected trace rows in stable order. Apply the server's storage policy before persisting captured content.

A 200 acknowledges the committed batch. The `accepted` count is the number of new spans and `duplicates` is the number of identical entries already represented. Their sum equals the number of entries submitted. An entry that deletion or expiry no longer admits is discarded and counted in `duplicates`: the server acknowledges it so the client releases it, and stores nothing. The [published examples](contracts/v1/fixtures/cases.json) cover a nested trace sent child-first, an identical retry, a masked and truncated span, malformed JSON, an atomic conflict and rejected version and privilege claims.

| HTTP status | Code | Condition |
| --- | --- | --- |
| 200 | — | Batch committed. An all-duplicate batch returns `accepted: 0`. |
| 400 | `malformed_json` | The body cannot be decoded as strict UTF-8 JSON with unique members. |
| 401 | `unauthenticated` | Ingestion credentials are missing, invalid or revoked. |
| 403 | `forbidden` | The authenticated credential class or scope disallows ingestion. |
| 409 | `span_conflict` | A project-scoped span ID is reused with different content. |
| 413 | `payload_too_large` | Body, decoded text or container depth exceeds its bound. |
| 415 | `unsupported_media_type` | Media type, charset or content encoding is unsupported. |
| 422 | `unsupported_schema_version` | The integer major is unrecognized. |
| 422 | `invalid_batch` | Structure, type, field semantics or a field bound is invalid. |
| 429 | `rate_limited` | The current ingestion quota is exhausted. |
| 503 | `temporarily_unavailable` | The service cannot commit or acknowledge the batch at present. |

Authenticate and apply transport gates before decoding. A parser may stop at the first malformed or oversized input encountered. The optional error `pointer` identifies a public schema location from the [error schema](contracts/v1/error.schema.json) using zero-based indices. Generate the request ID server-side. Omit raw input values, unknown property names, credentials and captured content from errors and logs.

| Outcome | SDK behavior |
| --- | --- |
| 200 with batch ID, accepted and duplicate counts | Release acknowledged items only after the server commit |
| 400, 401, 403, 409, 413, 415 or 422 | Stop retrying the unchanged request. Count a safe reason. Suspend export on invalid credentials. |
| 429 or transient 5xx, timeout or response loss | Retry identical spans within the age and attempt budget. Respect bounded Retry-After, use jitter, then count loss. |
| Redirect or malformed success | Do not forward credentials. Record a protocol failure and stop within the delivery budget. |

## Read, replay and evaluation surface

| Route family | Contract |
| --- | --- |
| `GET /v1/traces` and `GET /v1/traces/{id}` | Authorize project, time range, status and model. Use bounded cursors for lists and spans. Restrict payload fields by policy. |
| `POST /v1/traces/search` | Body-only permitted text and structured filters. Apply scope before matching and snippets. Never log the body. The project travels in the query string, the caller needs operator rights on a project that opted in, and a hit exists only for captured, unmasked text of that project. See [search](../apps/server/app/read/README.md#prompt-and-response-search). |
| `GET /v1/metrics` | Return trace counts, elapsed latency, known tokens, unknown counts and estimated spend by currency and rate version. |
| `POST /v1/replay/preview` | Resolve one eligible model span and permitted edits. Return destination label, sanitized diff, cost ceiling and expiring confirmation bound to actor, scope and request digest. |
| `POST /v1/replay` and `GET /v1/replay/{id}` | Confirm unchanged preview with an idempotency key. Return 202 and a durable result handle. Never modify the original. |
| `GET /v1/datasets`, `GET /v1/datasets/{id}/revisions` and `GET /v1/eval-runs` | Page [dataset, revision and run metadata](#dataset-and-run-lists), newest first. No case content. |
| `POST /v1/datasets` and revision routes | Store and read approved cases in [immutable dataset revisions](#dataset-revisions). |
| `POST /v1/eval-runs`, `GET /v1/eval-runs/{id}` and `POST /v1/eval-runs/{id}/cancel` | Bind revision, candidate outputs, an explicit baseline, evaluators and thresholds. Return a job handle and paged per-case results. See [evaluation runs](../apps/server/app/evaluation/README.md). |
| `DELETE /v1/projects/{project_id}/traces/{trace_id}` | Project admin session with Origin and CSRF. Return 202 once the trace is marked and hidden. Repeats return 202. Unknown and foreign traces return 404. |
| `POST` and `GET /v1/eval-runs/{id}/judgements` | Opt-in, budgeted, advisory model verdict on one case. One provider attempt per request. Never part of the run verdict. See [model judge](../apps/server/app/evaluation/README.md#model-judge). |
| Session, key and deletion routes | Require the appropriate credential class and project role. Revoke on logout and recheck rights before deferred work. Login also sets a device cookie that only selects a [login counter](../apps/server/app/core/README.md#dashboard-sessions) and is not a credential. |

Use descending `(started_at, trace_id)` ordering for trace pages. Bind opaque cursors to scope and filters and recheck permissions for every page. Concurrent updates may change subsequent pages. A fresh query resets the view.

## Dataset and run lists

The three lists need a dashboard session and any membership in the project of
`?project_id=<uuid>`. They take `limit` (1–100, default 50) and `cursor`. Any
other or repeated parameter returns `400`. `next_cursor` is `null` on the last
page. A cursor is signed and works only for the list, project and dataset that
issued it. Rows are ordered by descending creation time, then ID.

| Route | Result |
| --- | --- |
| `GET /v1/datasets` | `datasets`: `dataset_id`, `name`, `created_at` and `latest_revision` (the last published: `revision_id`, `version`, `created_at`), or `null` when it has none. |
| `GET /v1/datasets/{dataset_id}/revisions` | `dataset_id` and `revisions`: `revision_id`, `version`, `created_at`, `case_count`. |
| `GET /v1/eval-runs` | `runs`: `eval_run_id`, `dataset_id`, `revision_id`, `label`, `created_at`, `state`, `outcome`, `expected_cases`, `counts`, `baseline_run_id`. `counts` is `null` unless the run completed. |

The lists omit what the single reads hide. A revision past the dataset expiry
boundary is not listed. Nor is a run of such a revision, or of one with a
source trace still being deleted. A dataset older than the boundary with no
revision inside it is not listed, and its revision list returns the same
`404 forbidden` as an unknown or foreign dataset.

## Dataset revisions

Every route below requires a dashboard session and `?project_id=<uuid>`. POST
also requires an allowed `Origin`, the session's `X-CSRF-Token` and an operator
or admin membership in that project. An ingest key has no access. GET allows
all project members and applies a separate content check for captured values.

| Route | Body and result |
| --- | --- |
| `POST /v1/datasets` | `{"name":"Harbor library"}` (1–128 printable characters including a nonblank character). Returns 201 with `dataset_id` and `name`. |
| `POST /v1/datasets/{dataset_id}/revisions` | A positive integer `version` (up to 2,147,483,647) and a `cases` array. Returns 201 with `dataset_id`, `revision_id` and `version` after all cases commit. |
| `GET /v1/datasets/{dataset_id}/revisions/{revision_id}` | Returns both IDs, `version`, UTC `created_at` and ordered `cases`. A case is identified by the revision UUID and its one-based `position`. |

```json
{
  "version": 1,
  "cases": [
    {
      "provenance": "synthetic",
      "input": {"question": "When does the harbor library open?"},
      "expected_output": "09:00"
    },
    {
      "provenance": "capture",
      "source_trace_id": "00000000-0000-0000-0000-000000000001",
      "source_span_id": "00000000-0000-0000-0000-000000000002"
    }
  ]
}
```

- Submit 1–50 cases as strict UTF-8 JSON with unique member names and no extra
  properties in the request or case envelopes. The body and sum of stored
  compact JSON values each have a 256 KiB limit. Each synthetic value accepts
  any JSON type including null, with a 64 KiB compact UTF-8 JSON limit and at
  most eight levels of nested arrays or objects. The ingestion JSON rules for
  Unicode and safe numbers apply. Synthetic cases are visible to project
  members and should contain fictional data.
- Each capture case selects one existing span of the specified trace in the
  same project. It requires `READ_CONTENT` with search text opted in. Both
  fields need usable text in the credential-filtered search projection.
  They are copied as JSON strings, with the SDK's masked placeholders removed
  and the full projected text checked again for credential shapes. Captured
  and truncated text can contribute. The projection flattens structured
  content and may contain partial text. The 64 KiB limit applies to each copy.
- The revision fixes case positions, synthetic values and capture lineage.
  Each captured case includes both source IDs and `lineage_status`.
  `available` means both projected fields remain linked to the snapshot.
  Only callers with `READ_CONTENT` can see its `input` and `expected_output`.
  Deleting either source projection row, deleting its span, or disabling
  search deletes the snapshot and leaves a `tombstoned` case with its IDs and
  position. Reads omit both values for a tombstone. Reingesting the same IDs
  or enabling search again leaves the old case tombstoned. Evaluation
  consumers must count that position as unavailable and preserve the original
  denominator.
- A project can store up to 100 datasets and 1,000 revisions across its datasets.
  A create at the relevant limit returns `429 rate_limited` with `Retry-After`.
  A duplicate version number still returns `409 revision_conflict` at capacity.
  Concurrent write conflicts may also return 409. Choose another version for
  a new case set. Existing revisions have no edit or delete method. Missing,
  foreign and unavailable references share `404 forbidden`. Invalid
  case shapes and value bounds return `400 malformed_json`. Oversized wire
  requests return `413 payload_too_large`, unsupported representations
  return 415, missing sessions return 401 and failed Origin or CSRF checks
  return 403. Rejected revisions leave no partial case set.

## Logical data model

| Relations | Integrity and lifecycle |
| --- | --- |
| projects, principals, memberships, sessions, ingest_keys | Project roles and expiration. Store only credential digests where applicable. |
| traces, spans | Unique project + trace and project + span. Composite project/trace reference on spans. Index project/time/ID and project/trace/start. |
| prices, usage_estimates | Effective interval, provider, model, token class, rate unit, version and currency. Preserve historical calculations. |
| datasets, dataset_revisions, dataset_cases, dataset_capture_content | Immutable ordered cases with durable lineage and a removable capture snapshot. |
| jobs, reservations, replays | Unique project, actor, operation and idempotency key. Bind a payload digest, source, attempt state, lease and budget. |
| eval_runs, eval_results | Reference exact revisions. Unique run, case and evaluator version within project. |
| retention_events, trace_deletions, deleted_spans | Minimal content-free metadata with finite [retention](OPERATIONS.md#retention-and-deletion). Prevent resurrection during retries and restore. |

All project relationships include the project key. A caller cannot supply trusted price, permission, job state or budget fields. Out-of-order spans must never be joined by span ID alone.

**Cost fixture** — For synthetic rates of 2 and 6 currency units per million input and output tokens, a call with 1,000 input and 500 output tokens costs 0.005 units. Duplicate delivery contributes zero additional cost. Use decimal arithmetic and round only for display. An unpriced call increments the unknown count. Never combine currencies.

## Durable work

1. Check actor, project, intent, current policy and spend ceiling. Atomically reserve funds and persist a queued job. Same key and digest returns the existing handle. A changed digest returns 409.
2. Claim a lease and recheck authorization before dispatch. Cancel queued work after revocation. Record dispatch intent before an outbound request. Disable hidden provider retries.
3. Complete once against the current lease version and settle actual usage. A pre-dispatch failure can release its reservation. An ambiguous dispatch holds the reservation in an unknown state pending reconciliation.
4. Evaluate every expected case as pass, fail, error or skipped. Report counts and the total expected denominator. Missing required results or infrastructure errors prevent a passing verdict. Freeze baseline selection and threshold rules per run. Keep probabilistic judge results separate by default.

   Offline regressions count transitions from a baseline pass to a candidate
   non-pass. A baseline may pass with failed cases under its own thresholds.
   The API and offline command expose the chosen baseline ID, its thresholds,
   and its failed-case count. Baseline selection is explicit.
