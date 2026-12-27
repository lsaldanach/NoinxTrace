# HTTP boundary

[Repository map](../../../../../docs/STRUCTURE.md)

Validate caller, scope, media type and resource limits before passing data to domain services.

## Implemented routes

| Route | Credential | Result |
| --- | --- | --- |
| `POST /v1/session` | none, allowed `Origin` | Login. Sets the session and device cookies and returns the principal, memberships and CSRF token. |
| `GET /v1/session` | cookie | Current principal and a fresh view of its memberships. |
| `DELETE /v1/session` | cookie, origin, CSRF | Revokes the session and clears the cookie (204). |
| `GET /v1/projects/{id}` | cookie, viewer or above | Project name and the caller's role. |
| `/v1/projects/{id}/ingest-keys` (list, create) and `/{public_id}/rotate`, `/revoke` | cookie, administrator; writes need origin and CSRF | Key administration. |
| `POST /v1/ingest` | bearer ingest key | Commit a completed span batch and return `batch_id`, `accepted` and `duplicates`. |
| `POST /otlp/v1/traces` | bearer ingest key | Map and commit an OTLP batch when the [optional adapter](../../../../../docs/INTEGRATIONS-OTLP.md) is enabled. |
| `GET /v1/traces` | cookie, viewer or above | List trace summaries with structured filters. |
| `GET /v1/traces/{trace_id}` | cookie, viewer or above | Inspect one trace summary and a page of span metadata. |
| `DELETE /v1/projects/{id}/traces/{trace_id}` | cookie, administrator, origin and CSRF | Request [deletion of one trace](../../../../../docs/OPERATIONS.md#retention-and-deletion) (202). |
| `POST /v1/traces/search?project_id=` | cookie, operator or above on an opted-in project; origin and CSRF | Scoped search of permitted prompt and response text. Terms travel in the body only. See [search](../../read/README.md#prompt-and-response-search). |
| `POST /v1/datasets?project_id=` and `POST /v1/datasets/{id}/revisions?project_id=` | cookie, operator or admin, origin and CSRF | Create a dataset and publish a bounded revision. Capture sources also require content access. |
| `GET /v1/datasets?project_id=` | cookie, project member | Page datasets, newest first, with each one's most recently published revision. |
| `GET /v1/datasets/{id}/revisions?project_id=` | cookie, project member | Page a dataset's revisions, newest first, without their cases. |
| `GET /v1/datasets/{id}/revisions/{revision_id}?project_id=` | cookie, project member | Read an exact [dataset revision](../../../../../docs/CONTRACTS.md#dataset-revisions), with captured values visible by policy. |
| `GET /v1/metrics` | cookie, viewer or above | Trace timing, leaf usage and spend by price version and currency. |
| `POST /v1/replay/preview`, `POST /v1/replay`, `GET /v1/replay/{id}` | cookie, operator or admin with project opt-in; writes need Origin and CSRF | Preview and confirm a single text-only model replay, then read its status. |
| `GET /v1/eval-runs?project_id=` | cookie, project member | Page run summaries, newest first: state, outcome and counts, without per-case results. |
| `POST /v1/eval-runs?project_id=`, `GET /v1/eval-runs/{id}?project_id=`, `POST /v1/eval-runs/{id}/cancel?project_id=` | cookie; operator or admin to submit and cancel (the creator or an admin cancels), any member reads; writes need Origin and CSRF | Queue an offline regression run, read its verdict and paged per-case statuses, cancel it before a worker claims it. See [evaluation runs](../../evaluation/README.md). |
| `GET /v1/eval-runs/{id}/judgements?project_id=` | cookie, project member | List the advisory [model judge](../../evaluation/README.md#model-judge) requests of a run and their results. |
| `POST /v1/eval-runs/{id}/judgements?project_id=` | cookie, operator or admin, origin and CSRF, `Idempotency-Key`; the project needs an approved judge model and budget | Send one case of a finished run to the model judge and return its handle (202). |
| `GET /healthz`, `GET /readyz` (also `HEAD`) | none | Plain-text liveness, and readiness against the database schema revision (`200` or `503`). |

`deps.py` provides `ingest_principal` (bearer key only), `dashboard_session` and
`project_access(action)`. Every response carries
`Cache-Control: no-store` and `X-Content-Type-Options: nosniff`, and all but the
probes carry a server-assigned `X-Request-ID`. Error bodies have `code` and
`request_id`, with an optional public schema `pointer` on ingestion errors. They
carry no SQL, stack traces or provider credentials. Project and key
routes return `403 forbidden` for foreign projects and insufficient roles. A state conflict on a
key returns `409` with code `forbidden`, and a body that fails validation returns
`400 malformed_json`. The contract has no `not_found`, `conflict` or
`invalid_request` code, so these reuse the closest one.

## Trace metrics

Pass `project_id` and either a single `trace_id` or the trace list's optional
`started_from` and `started_before` bounds. The same 31-day window, session,
membership, query-size and timeout rules apply. The response covers every
span of each selected trace, including spans finishing outside the window.

`elapsed_trace_ns_sum` sums the interval from earliest start to latest end
within each trace. `span_duration_ns_sum` sums all durations including overlap.
Usage counts each model span with no recorded child in that project and trace.
A late child can change the set of leaves. Known token totals are null when
no leaf reports that direction. Missing input and output counts can overlap.

`estimated_spend` contains exact decimal strings grouped by currency, price
version, provider and model. Unknown calls contribute only to known token
counts and the relevant unknown counters. `unknown_cost_by_reason` distinguishes
`missing_usage`, `missing_price` and legacy `not_estimated` spans. More than
1,024 combined price and unknown groups returns `413 payload_too_large` so
the caller can narrow the query.

## Model replay

Use exactly one `project_id` query parameter on each replay endpoint.
Projects require separate replay and search opt-ins and a provisioned job
budget. A source must be a model span in the specified trace and project
with usable input in the permitted search projection. That projection may
contain partial, flattened text. The replay sends one new user message with
the approved replacement text. Historical roles and tools are never executed.

1. POST a JSON object to `/v1/replay/preview` with `trace_id`, `span_id`,
   `provider`, `model` and `prompt`. The response contains the external
   destination, sanitized `diff.before` and `diff.after`, versioned
   `estimate`, `preview_token`, `idempotency_key` and `expires_at`
   (Unix seconds). Review the sanitized replacement before confirming.
2. POST the same fields plus `preview_token` to `/v1/replay`. Send the
   issued key as `Idempotency-Key`. A confirmation is valid for five minutes
   and is bound to the actor, project, source, edits, route and price.
   A changed or expired grant, unavailable price or insufficient budget
   returns `409 forbidden`. If access or an eligibility prerequisite changes
   during the final dispatch check, the response is `404 forbidden`.
3. The confirmation returns `202` with a content-free handle: `replay_id`,
   `source_span_id`, state, currency, ceiling and actual units, and
   `"result": null`. It does not re-evaluate policy after the dispatch, so a
   caller whose access was revoked during the provider call still learns that
   the request was accepted. Concurrent confirmations can see `dispatching`
   with the same ID. GET `/v1/replay/{id}` returns the same fields and the
   result text. It always requires current project access and the original
   actor, and otherwise returns `404 forbidden`. After dispatch starts,
   repeating the confirmation cannot resend and returns the handle again.
   Rotation of the active ingest pepper invalidates confirmation tokens.

   Confirmation status codes. A client may say that nothing was sent only for
   a code in the first group.

   | Code | When | Sent? |
   | --- | --- | --- |
   | `401` | Missing, expired or revoked session. | No |
   | `409 forbidden` | Changed, expired or malformed grant, key mismatch, unavailable price, or budget. | No |
   | `429 rate_limited` | No dispatch slot, or the operator or project is busy. | No |
   | `400`, `403`, `404`, `413`, `415`, `503` | Bad input, CSRF or Origin, lost eligibility, timeouts. The same codes can follow a send, for example `404` when a role is revoked during the final check and `503` after the provider call. | Unknown |
   | `202` | Handle returned. Read the state and the result with GET. | Yes |

   On any code in the unknown group the client must keep the same key and
   token and check status. It must not claim that nothing was sent.

Requests reject unknown fields, non-JSON representations and bodies beyond
27,000 bytes. The replay allows up to 4,096 UTF-8 bytes of prompt and 512
output tokens. The USD price estimate uses the approved prompt byte count
plus a framing allowance and the maximum output tokens. The cent-rounded
reservation is capped at USD 1 per call and checked against the project
budget. Provider-reported usage settles against the confirmed price and
bounds. A call that [cannot have been charged](../../../../../docs/PROVIDERS.md#failed-calls)
ends as `failed` with zero spend. Other provider failures and expired
dispatches are uncertain and hold their reservation. The same request is never
retried against the provider.

The final authorization statement rechecks live session, actor membership,
project flags and price before the durable dispatch commit. A request already
authorized by that statement can finish after revocation. Up to four
confirmations across all API instances can hold dispatch slots, and one operator in one
project can hold at most two previews and two dispatches at once, and four
previews can be in flight across all operators; further requests return
`429 rate_limited` with `Retry-After: 1`. Lone surrogates in a
request return `400`. Any failure after the provider answers successfully leaves the job
`uncertain` with its reservation held. Replay payloads and results are text
data and must be rendered as text.

## Trace reads

Both routes require a `project_id` query parameter. An unauthorized or unknown
project and an out-of-scope or unknown trace return the same `404 forbidden`
body. A missing or invalid session returns `401 unauthenticated`. Invalid
queries and cursors return `400 malformed_json`, using the existing v1 codes.
The encoded query string is capped at 8 KiB.
Read statements time out after two seconds and return `503 temporarily_unavailable`.

Set `limit` to 1–100 on either route. The default is 25. Pass the opaque
`next_cursor` back as `cursor` with the same project, route, and filters. A null
cursor ends the current result set. Rotating the active ingest pepper invalidates
existing cursors. Each request rechecks membership. New traces or spans can
appear beyond the cursor between requests. Late spans can move a trace's start
and change its position. Start a fresh query to refresh the view.

The list returns `traces` and `next_cursor`, ordered by descending
`(started_at, trace_id)`. These optional query parameters filter the list.

| Parameter | Meaning |
| --- | --- |
| `started_from`, `started_before` | Inclusive lower and exclusive upper trace start in UTC with a `Z` suffix. The range is at most 31 days, within 2000–2099. One bound selects up to 31 days adjacent to that bound. The default is the 31 days before the first page request. |
| `status` | A span has status `success`, `error` or `cancelled`. |
| `model` | A span has this exact model label (up to 128 characters). |
| `attributes` | URL-encoded JSON object with one or both of `environment` and `service.name`, each an exact string value of 1–128 characters. All specified entries must be contained in the span's stored JSONB. Ingestion drops incoming attributes, so the filter matches only rows with retained attributes. |

When combined, `status`, `model` and `attributes` must match the same span.
Trace summaries include start and update timestamps, span and error counts,
and sums of known token counts.

Detail returns `trace`, `spans` and `next_cursor`, with spans in ascending
`(started_at, span_id)` order. `parent_missing` marks a non-null parent ID that
has no match in the same project and trace. Parents on another page still count
as present. `trace.partial` marks an empty or incomplete graph, including
cycles. For traces above 1,024 spans, `graph_checked` is false and `partial`
is conservatively true. Parent checks still apply to each returned span.
Capture fields contain only `masked` or `omitted` state, or null if no state was
reported. The response excludes capture values and attribute objects. Events
include names and offsets and errors include safe class and code identifiers.
Event arrays above 32 KiB in stored JSON text are omitted from the span response.

## Span ingestion

The [v1 contract](../../../../../docs/CONTRACTS.md#ingestion) defines the accepted
JSON, wire limits and error codes. An ingest key supplies the project. Missing,
invalid or revoked keys return `401 unauthenticated`. A `200` is sent after the
span transaction commits. Retry the same spans after response loss or a transient
failure. Reusing a span ID with different content returns `409 span_conflict`
for the whole batch.
The server tests check ingestion against the published contract fixtures.

The storage policy retains span metadata and event names and offsets. It masks
capture values, drops span and event attribute objects, and keeps `omitted` and
`masked` markers as submitted. The server compares a fingerprint of the complete
validated submission, including data excluded by this policy. Metadata labels are
client-supplied, so keep sensitive data out of them.

Each admitted request spends one token from the project bucket and one from the
verified ingest key's bucket, including requests that later fail validation.
If either bucket is exhausted, the request returns `429 rate_limited` with
`Retry-After` in seconds. These settings apply across all API instances.

| Variable | Default | Range |
| --- | --- | --- |
| `NOINXTRACE_INGEST_BURST` | 20 requests per project | 1–1000 |
| `NOINXTRACE_INGEST_REQUESTS_PER_MINUTE` | 60 requests per project | 1–60000 |
| `NOINXTRACE_INGEST_KEY_BURST` | 10 requests per key | 1–1000 |
| `NOINXTRACE_INGEST_KEY_REQUESTS_PER_MINUTE` | 30 requests per key | 1–60000 |
| `NOINXTRACE_INGEST_BODY_TIMEOUT_SECONDS` | 10 seconds total to read the body | 1–300 |
| `NOINXTRACE_INGEST_MAX_IN_FLIGHT` | 32 requests across all API instances | 1–1024 |
| `NOINXTRACE_SEARCH_MAX_CONCURRENT_PER_PROJECT` | 2 searches per project across all instances (`429 rate_limited`, `Retry-After: 1`) | 1–32 |

The server reserves a slot before reading the body and holds it through commit.
One project may hold at most `max(1, MAX_IN_FLIGHT // 4)` of them (8 by
default), even when it is the only project. A full deployment or project share
rejects immediately. If the total read deadline expires, the
worker stops reading without opening a span transaction. Both cases return
`503 temporarily_unavailable` with `Retry-After: 5`.

### Known limits

- Quota state is stored in PostgreSQL, so it applies across instances and
  survives restarts. Each admitted request adds a short write transaction,
  serialized per project. See
  [replicas](../../../../../docs/OPERATIONS.md#run-more-than-one-api-instance).
- Bearer verification touches the database before quota admission. Configure
  pre-authentication rate limiting at the edge proxy. The
  [hardening guide](../../../../../docs/HARDENING.md#13-reverse-proxy-example)
  has a reverse proxy example.

Apply schema revision `0004_ingest_fingerprint` before starting this route. A span
written before that revision has no fingerprint and a retry for its ID returns
`409`. Downgrading removes fingerprints, so restoring this revision after a
downgrade cannot recover duplicate detection for rows already present.
The upgrade commits the column and constraint before validating existing rows.
If validation fails, fix the cause and retry the upgrade. The constraint already
applies to new writes at that point.

## Ingest key routes

The project administrator routes for ingest keys (create, list metadata, rotate,
revoke) call `app.core.ingest_keys.IngestKeyService`; see
[Ingest keys](../../core/README.md#ingest-keys).

- Only the create and rotate responses contain the full key, with
  `Cache-Control: no-store`. List and revoke responses carry metadata only.
- Every cause of `InvalidIngestKey` produces the same `401 unauthenticated`
  body, with no key or pepper detail.
- Ingestion takes the project from the verified key, never from client input.
- Startup calls `load_peppers()` and stops on `PepperConfigError`.
- Key logs identify a key by its public ID prefix only. Committed changes are
  also logged with the project, principal and opaque request ID.
