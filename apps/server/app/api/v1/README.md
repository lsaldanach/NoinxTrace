# HTTP boundary

[Repository map](../../../../../docs/STRUCTURE.md)

Validate caller, scope, media type and resource limits before passing data to domain services.

## Implemented routes

| Route | Credential | Result |
| --- | --- | --- |
| `POST /v1/session` | none, allowed `Origin` | Login. Sets the cookie and returns the principal, memberships and CSRF token. |
| `GET /v1/session` | cookie | Current principal and a fresh view of its memberships. |
| `DELETE /v1/session` | cookie, origin, CSRF | Revokes the session and clears the cookie (204). |
| `GET /v1/projects/{id}` | cookie, viewer or above | Project name and the caller's role. |
| `/v1/projects/{id}/ingest-keys` (list, create) and `/{public_id}/rotate`, `/revoke` | cookie, administrator; writes need origin and CSRF | Key administration. |
| `POST /v1/ingest` | bearer ingest key | Commit a completed span batch and return `batch_id`, `accepted` and `duplicates`. |

`deps.py` provides `ingest_principal` (bearer key only), `dashboard_session` and
`project_access(action)`. Every response carries
`Cache-Control: no-store`, a server-assigned `X-Request-ID` and
`X-Content-Type-Options: nosniff`. Error bodies have `code` and `request_id`,
with an optional public schema `pointer` on ingestion errors. Foreign projects
and insufficient dashboard roles return `403 forbidden`. A state conflict on a
key returns `409` with code `forbidden`, and a body that fails validation returns
`400 malformed_json`. The contract has no `not_found`, `conflict` or
`invalid_request` code, so these reuse the closest one.

## Planned contents

`traces.py`, `playground.py`, dataset and evaluation routes.

## Span ingestion

The [v1 contract](../../../../../docs/CONTRACTS.md#ingestion) defines the accepted
JSON, wire limits and error codes. An ingest key supplies the project. Missing,
invalid or revoked keys return `401 unauthenticated`. A `200` is sent after the
span transaction commits. Retry the same spans after response loss or a transient
failure. Reusing a span ID with different content returns `409 span_conflict`
for the whole batch.

The storage policy retains span metadata and event names and offsets. It masks
capture values, drops span and event attribute objects, and keeps `omitted` and
`masked` markers as submitted. The server compares a fingerprint of the complete
validated submission, including data excluded by this policy. Metadata labels are
client-supplied, so keep sensitive data out of them.

Quota is per project and process. Every authenticated attempt spends one request
token. `NOINXTRACE_INGEST_BURST` defaults to 20 (range 1–1000), and
`NOINXTRACE_INGEST_REQUESTS_PER_MINUTE` defaults to 60 (range 1–60000). An exhausted
bucket returns `429 rate_limited` with `Retry-After` in seconds. Each worker
has its own budget and restarts refill it.

Apply schema revision `0004_ingest_fingerprint` before starting this route. A span
written before that revision has no fingerprint and a retry for its ID returns
`409`. Downgrading removes fingerprints, so restoring this revision after a
downgrade cannot recover duplicate detection for rows already present.

## Ingest key routes

NT-06 mounts the project administrator routes for ingest keys (create, list metadata, rotate, revoke) and calls `app.core.ingest_keys.IngestKeyService`; see [Ingest keys](../../core/README.md#ingest-keys). The routes must meet these conditions.

- Return the full key only in the create and rotate response, with `Cache-Control: no-store`. List and revoke responses carry metadata only.
- Map `InvalidIngestKey` to one `401 unauthenticated` body for every cause, with no key or pepper detail.
- Resolve the project from the verified key, never from client input. Pass `project_id` to `verify` when a route already knows it.
- Call `load_peppers()` at startup and stop on `PepperConfigError`.
- Log only the public ID prefix and an opaque request ID.

## Review checkpoint

Keep provider credentials, SQL and stack traces out of responses. Check parity with SDK contract fixtures.
