# HTTP boundary

**Planned module** · [Repository map](../../../../../docs/STRUCTURE.md)

Validate caller, scope, media type and resource limits before passing data to domain services.

## Implemented routes

| Route | Credential | Result |
| --- | --- | --- |
| `POST /v1/session` | none, allowed `Origin` | Login. Sets the cookie and returns the principal, memberships and CSRF token. |
| `GET /v1/session` | cookie | Current principal and a fresh view of its memberships. |
| `DELETE /v1/session` | cookie, origin, CSRF | Revokes the session and clears the cookie (204). |
| `GET /v1/projects/{id}` | cookie, viewer or above | Project name and the caller's role. |
| `/v1/projects/{id}/ingest-keys` (list, create) and `/{public_id}/rotate`, `/revoke` | cookie, administrator; writes need origin and CSRF | Key administration. |

`deps.py` provides `ingest_principal` (bearer key only) for the ingest route to
come, `dashboard_session` and `project_access(action)`. Every response carries
`Cache-Control: no-store`, a server-assigned `X-Request-ID` and
`X-Content-Type-Options: nosniff`. Error bodies are exactly `code` and
`request_id` from `docs/contracts/v1/error.schema.json`. Missing keys, foreign
projects and insufficient roles all return `403 forbidden`; a state conflict on a
key returns `409` with code `forbidden`, and a body that fails validation returns
`400 malformed_json`. The contract has no `not_found`, `conflict` or
`invalid_request` code, so these reuse the closest one.

## Planned contents

`ingest.py`, `traces.py`, `playground.py`, dataset and evaluation routes.

## Ingest key routes

NT-06 mounts the project administrator routes for ingest keys (create, list metadata, rotate, revoke) and calls `app.core.ingest_keys.IngestKeyService`; see [Ingest keys](../../core/README.md#ingest-keys). The routes must meet these conditions.

- Return the full key only in the create and rotate response, with `Cache-Control: no-store`. List and revoke responses carry metadata only.
- Map `InvalidIngestKey` to one `401 unauthenticated` body for every cause, with no key or pepper detail.
- Resolve the project from the verified key, never from client input. Pass `project_id` to `verify` when a route already knows it.
- Call `load_peppers()` at startup and stop on `PepperConfigError`.
- Log only the public ID prefix and an opaque request ID.

## Review checkpoint

Keep provider credentials, SQL and stack traces out of responses. Check parity with SDK contract fixtures.
