# Runtime boundaries

**Partly implemented** · [Repository map](../../../../docs/STRUCTURE.md)

Own settings, session and key checks, database pool lifecycle, quotas and safe outbound policy.

## Ingest keys

`ingest_keys.py` implements the key service from [NT-35](https://github.com/lsaldanach/NoinxTrace/issues/42) as a library. It defines no HTTP routes. NT-06 owns bootstrap, sessions, roles, origin and CSRF checks. It mounts the key administration routes under `api/v1` and calls this service instead of storing credentials itself.

A key has the form `nxt_<public id>_<secret>`: a 32-character lowercase hex lookup ID from `secrets.token_hex(16)` and a 64-character hex secret from `secrets.token_hex(32)` (256 bits). Parsing is strict and returns nothing for any other shape.

The database stores the public ID, the pepper version, a 32-byte digest and metadata (`created_at`, `expires_at`, `last_used_at`, `revoked_at`, `rotated_at`). The digest is HMAC-SHA-256 over a context label, the public ID and the secret, keyed with the server pepper. A high-entropy secret needs no slow password hash. The key is returned once, in `IssuedIngestKey.key`. Nothing stores or recomputes it. `repr` and `str` of results, peppers and the service never include the secret or a pepper.

| Call | Behavior |
| --- | --- |
| `IngestKeyService.create(session, project_id, expires_at=None)` | Issues a key for one project. |
| `verify(session, presented, project_id=None, request_id=None)` | Looks up the public ID, compares digests with `hmac.compare_digest` and returns the project. An unknown ID, malformed key, wrong secret, retired pepper, foreign project, revoked key and expired key raise the same `InvalidIngestKey`. Unknown and malformed keys still run one dummy digest comparison. The rejection reason is logged with the key prefix only. |
| `rotate(session, project_id, public_id, overlap=None, expires_at=None)` | Issues a successor. The predecessor stays valid until `now + overlap`, then fails. The overlap defaults to one day, is configurable and never exceeds 30 days. A key rotates once, and revoked or expired keys do not rotate. |
| `revoke(session, project_id, public_id)` | Sets `revoked_at`. Repeating it keeps the first time. |
| `list_keys(session, project_id)` | Returns metadata only. |

Every method reads the database and caches nothing, so a revocation applies to the next `verify`. `verify` raises no outcome other than `InvalidIngestKey`; the caller turns it into one `401 unauthenticated` response with no detail. `last_used_at` is written at most once per interval (five minutes by default) through a conditional update. The caller owns the transaction and must not hold it open across the request body. Scope is the project only: a verified key authorizes `POST /v1/ingest` for that project and nothing else.

Rotation and revocation emit an `IngestKeyEvent` to an optional `audit` callback and a log line. Both carry the project ID, the action and the first eight characters of the public ID. The library emits no metrics.

## Pepper configuration

The pepper never lives in the database or in source. Call `load_peppers()` once at startup and stop the process if it raises `PepperConfigError`. The function refuses a missing, short (under 32 bytes), oversized, repetitive or placeholder-looking value without echoing it.

| Variable | Meaning |
| --- | --- |
| `NOINXTRACE_INGEST_KEY_PEPPER` | Current pepper value. |
| `NOINXTRACE_INGEST_KEY_PEPPER_FILE` | Path of a mounted file holding the current pepper. Set only one of the two. A trailing newline is dropped. |
| `NOINXTRACE_INGEST_KEY_PEPPER_VERSION` | Positive integer from 1 to 65535. Defaults to 1. New keys record it. |
| `NOINXTRACE_INGEST_KEY_PREVIOUS_PEPPER`, `NOINXTRACE_INGEST_KEY_PREVIOUS_PEPPER_FILE`, `NOINXTRACE_INGEST_KEY_PREVIOUS_PEPPER_VERSION` | Optional older pepper that only verifies existing keys. The version is required with it and must differ. |
| `NOINXTRACE_INGEST_KEY_ROTATION_OVERLAP_SECONDS` | Default rotation overlap read by `load_rotation_overlap()`. |

To change the pepper, set a new value and version and move the old one to the previous variables. Rotate every key so its successor uses the new pepper, then remove the previous pepper. Keys that depend on a removed pepper stop authenticating, because a digest cannot be recomputed without the secret.

## Planned contents

Configuration, principal resolution, authorization and provider registry modules.

## Review checkpoint

Fail closed on invalid settings. Never log credentials, URLs containing secrets or captured payloads.
