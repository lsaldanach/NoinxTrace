# HTTP boundary

**Planned module** · [Repository map](../../../../../docs/STRUCTURE.md)

Validate caller, scope, media type and resource limits before passing data to domain services.

## Planned contents

`ingest.py`, `traces.py`, `playground.py`, session, dataset and evaluation routes.

## Ingest key routes

NT-06 mounts the project administrator routes for ingest keys (create, list metadata, rotate, revoke) and calls `app.core.ingest_keys.IngestKeyService`; see [Ingest keys](../../core/README.md#ingest-keys). The routes must meet these conditions.

- Return the full key only in the create and rotate response, with `Cache-Control: no-store`. List and revoke responses carry metadata only.
- Map `InvalidIngestKey` to one `401 unauthenticated` body for every cause, with no key or pepper detail.
- Resolve the project from the verified key, never from client input. Pass `project_id` to `verify` when a route already knows it.
- Call `load_peppers()` at startup and stop on `PepperConfigError`.
- Log only the public ID prefix and an opaque request ID.

## Review checkpoint

Keep provider credentials, SQL and stack traces out of responses. Check parity with SDK contract fixtures.
