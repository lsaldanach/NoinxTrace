# Runtime boundaries

[Repository map](../../../../docs/STRUCTURE.md)

This package owns settings, session and key checks, authorization, encryption and operational metrics. Batch admission is in `app.ingest.quota` and `app.db.admission`. Provider policy and transport live in `app.provider_gateway`.

Invalid settings stop startup. Logs never carry credentials, URLs containing
secrets or captured payloads.

## Ingest keys

`ingest_keys.py` implements the key service. The [key administration routes](../api/v1/README.md#implemented-routes) use this service after validating the dashboard session and project role. Writes also check origin and CSRF.

A key has the form `nxt_<public id>_<secret>`: a 32-character lowercase hex lookup ID from `secrets.token_hex(16)` and a 64-character hex secret from `secrets.token_hex(32)` (256 bits). Parsing is strict and returns nothing for any other shape.

The database stores the public ID, the pepper version, a 32-byte digest and metadata (`created_at`, `expires_at`, `last_used_at`, `revoked_at`, `rotated_at`). The digest is HMAC-SHA-256 over a context label, the public ID and the secret, keyed with the server pepper. A high-entropy secret needs no slow password hash. The key is returned once, in `IssuedIngestKey.key`. Nothing stores or recomputes it. `repr` and `str` of results, peppers and the service never include the secret or a pepper.

| Call | Behavior |
| --- | --- |
| `IngestKeyService.create(session, project_id, expires_at=None)` | Issues a key for one project. |
| `verify(session, presented, project_id=None, request_id=None)` | Looks up the public ID, compares digests with `hmac.compare_digest` and returns the project. An unknown ID, malformed key, wrong secret, retired pepper, foreign project, revoked key and expired key raise the same `InvalidIngestKey`. Unknown and malformed keys still run one dummy digest comparison. Malformed keys log at DEBUG. Other rejections log at INFO with a short public ID prefix when available. |
| `rotate(session, project_id, public_id, overlap=None, expires_at=None)` | Issues a successor. The predecessor stays valid until `now + overlap`, then fails. The overlap defaults to one day, is configurable and never exceeds 30 days. A key rotates once, and revoked or expired keys do not rotate. |
| `revoke(session, project_id, public_id)` | Sets `revoked_at`. Repeating it keeps the first time. |
| `list_keys(session, project_id)` | Returns metadata only. |

Each `verify` reads the database. Under PostgreSQL's default `READ COMMITTED` isolation, a revocation committed before the lookup blocks authentication. When `last_used_at` is due, verification locks and refreshes the row, then rechecks revocation and expiry before updating it. A verification that has passed its final check may finish while revocation is in progress. Failed authentication raises `InvalidIngestKey`, which the caller maps to a detail-free `401 unauthenticated` response.

Usage updates default to five minutes apart and the service rejects intervals shorter than one minute at construction. An injected clock must return a timezone-aware datetime. The service checks it at construction and normalizes each reading to UTC. The caller owns the transaction and must end it before reading the request body. A verified key authorizes `POST /v1/ingest` for its project only.

Issuance, rotation and revocation emit a pre-commit intent log and optionally pass an `IngestKeyEvent` to the `audit` callback. Both include the action and the first eight characters of the public ID. The event also includes the project ID and timestamp. These records can exist after a rollback. Treat the caller's successful commit as confirmation of the change. The library emits no metrics.

## Pepper configuration

The pepper never lives in the database or in source. Call `load_peppers()` once at startup and stop the process if it raises `PepperConfigError`. The function refuses a missing, short (under 32 bytes), oversized, repetitive or placeholder-looking value without echoing it.

Generate 32 bytes with a cryptographically secure random generator and encode them as hex or base64. Store the encoded text as the pepper. For file-backed peppers, write the text without surrounding whitespace or a line ending. Older files that ended with CR or LF can have those line endings removed while preserving the value the server used. If surrounding spaces or tabs were part of the effective pepper, preserve that exact value through the environment during rotation so existing keys continue to verify.

| Variable | Meaning |
| --- | --- |
| `NOINXTRACE_INGEST_KEY_PEPPER` | Current pepper value. |
| `NOINXTRACE_INGEST_KEY_PEPPER_FILE` | Path of a mounted file holding the current pepper. Set only one of the two. Leading or trailing whitespace, including line endings, stops startup. |
| `NOINXTRACE_INGEST_KEY_PEPPER_VERSION` | Positive integer from 1 to 65535. Defaults to 1. New keys record it. |
| `NOINXTRACE_INGEST_KEY_PREVIOUS_PEPPER`, `NOINXTRACE_INGEST_KEY_PREVIOUS_PEPPER_FILE`, `NOINXTRACE_INGEST_KEY_PREVIOUS_PEPPER_VERSION` | Optional older pepper that only verifies existing keys. The version is required with it and must differ. |
| `NOINXTRACE_INGEST_KEY_ROTATION_OVERLAP_SECONDS` | Default rotation overlap read by `load_rotation_overlap()`. |

To change the pepper, set a new value and version and move the old one to the previous variables. Rotate every key so its successor uses the new pepper, then remove the previous pepper. Keys that depend on a removed pepper stop authenticating, because a digest cannot be recomputed without the secret.

## Dashboard sessions

Ingest keys and browser sessions are separate credentials on separate
surfaces. A key (`Authorization: Bearer`) is accepted only by ingest routes. A
session cookie is accepted only by dashboard routes. Presenting either on the
other surface returns the same `401 unauthenticated` body as no credential.

- **Passwords.** `passwords.py` hashes with Argon2id, floors the memory and time
  cost at the OWASP baseline, hashes outside the event loop behind a semaphore,
  compares against a dummy hash for unknown accounts, caps input at 256
  characters and rehashes at login when parameters change. The policy requires
  12 to 256 characters with at least five distinct characters.
- **Sessions.** `sessions.py` issues a 256-bit random token. The database keeps
  only a domain-separated SHA-256 digest, so a database read cannot replay a
  session. A session ends at the idle limit, the absolute limit, logout,
  password reset, account disabling or the per-account cap. Every check reads
  the database. Logout and revocation apply to the next request.
- **Cookie.** `__Host-noinxtrace_session` with `HttpOnly`, `Secure`,
  `SameSite=Strict`, `Path=/`, no `Domain` and a `Max-Age` equal to the absolute
  limit. `NOINXTRACE_COOKIE_SECURE=false` is accepted only when every allowed
  origin is loopback; the cookie then drops the `__Host-` prefix.
- **Device cookie.** Each successful login also sets
  `__Host-noinxtrace_device` (without the prefix when the session cookie drops
  it), with the same attributes and a 90-day `Max-Age`. It holds a random nonce,
  an expiry and an HMAC over the username, nonce and expiry, keyed from the
  ingest key peppers. It never authenticates and logout keeps it.
  `device_cookies.py` follows the OWASP
  [device cookie](https://owasp.org/www-community/Slow_Down_Online_Guessing_Attacks_with_Device_Cookies)
  pattern.
- **CSRF.** Safe methods need only the cookie. Every other dashboard method
  needs an `Origin` equal to an allowed origin and an `X-CSRF-Token` header. The
  token is an HMAC of the session token, returned by login and `GET /v1/session`
  and never stored. Login checks the origin only.
- **Login limits.** Attempts are counted in `auth_throttles` before the password
  is checked, so parallel guesses cannot exceed the limit. A login with a valid
  device cookie for the submitted username is held against that device alone
  (limit `NOINXTRACE_LOGIN_MAX_FAILURES`, cleared on success) and is neither
  counted against nor blocked by the two shared keys. Once spent it returns
  `429`. A missing, expired, malformed or other-user cookie counts as none, and
  then: one key per username
  (cleared on success) and one per address (IPv6 grouped by /64; a successful
  login still counts against it). Both hold digests only. Rows idle for two days
  are pruned, a bounded batch per attempt. A locked key returns `429 rate_limited` with `Retry-After`.
  Unknown accounts throttle exactly like known ones. The address comes from the
  ASGI client address; the app never reads `X-Forwarded-For`. See
  [Behind a proxy](../../README.md#behind-a-reverse-proxy).
- **Login and password reset.** The session is created in a transaction that
  locks the principal row (`SELECT ... FOR UPDATE`, as `set-password` does). If
  the password hash changed after it was verified, or the account was disabled,
  the login ends as the same `401`.
- **Host check.** Requests whose `Host` is not in the allowed set get the
  contract's `403 forbidden`. The set is `NOINXTRACE_ALLOWED_HOSTS` or, if unset,
  the hosts of the allowed origins.
- **Unexpected errors.** An outermost ASGI middleware answers `500
  temporarily_unavailable` with the contract body, logs only the exception type
  and request ID, and never re-raises, so no traceback reaches the server log.
- **Authorization.** `authorization.py` holds the action matrix from
  `docs/THREAT-MODEL.md` as data and denies by default. Conditional actions stay
  denied until the caller proves the condition. The project role is read from
  `memberships` on each request. A non-member, an unknown project and an invalid
  ID all return the same `403 forbidden`.

| Variable | Default | Meaning |
| --- | --- | --- |
| `NOINXTRACE_ALLOWED_ORIGINS` | required | Comma-separated dashboard origins. Non-loopback origins must be `https`. |
| `NOINXTRACE_ALLOWED_HOSTS` | hosts of the allowed origins | Comma-separated `Host` names (no port, scheme or wildcard) the server answers to. Set it when the API host differs from the dashboard host. |
| `NOINXTRACE_COOKIE_SECURE` | `true` | `true` or `false` only. |
| `NOINXTRACE_SESSION_IDLE_SECONDS` | 1800 | 60 to 86400. |
| `NOINXTRACE_SESSION_ABSOLUTE_SECONDS` | 28800 | 300 to 604800, at least the idle limit. |
| `NOINXTRACE_SESSION_MAX_ACTIVE` | 10 | Live sessions per account. |
| `NOINXTRACE_LOGIN_MAX_FAILURES` | 5 | Per username in the window. |
| `NOINXTRACE_LOGIN_MAX_FAILURES_PER_ADDRESS` | 20 | Per address in the window. |
| `NOINXTRACE_LOGIN_WINDOW_SECONDS` / `NOINXTRACE_LOGIN_LOCKOUT_SECONDS` | 900 / 900 | Counting window and lockout. |
| `NOINXTRACE_ARGON2_MEMORY_KIB`, `_TIME_COST`, `_PARALLELISM`, `_CONCURRENCY` | 19456, 2, 1, 4 | Values below the baseline are refused. |

Startup refuses an invalid value without echoing it.

## Health and operational metrics

The API provides anonymous liveness and readiness probes. Readiness requires
exactly one database revision equal to the Alembic head in the installed code.
Concurrent readiness requests share one database check per API process.
Database failures, including the two-second probe timeout, produce a static
503 and a fixed internal reason in the application log.

`NOINXTRACE_METRICS_PORT` enables a separate `GET /metrics` listener.
`NOINXTRACE_METRICS_HOST` defaults to `127.0.0.1` and accepts a numeric
loopback, IPv4 private (RFC 1918) or IPv6 unique-local address.
The API and dashboard have no operational scrape route.
See [Observe the service](../../../../docs/OPERATIONS.md#observe-the-service)
for database grants and listener setup.

The in-process registry uses fixed `result` and contract `code` label values.
Native ingestion records outcomes for `POST /v1/ingest`. `POST /otlp/v1/traces`
shares the commit metrics. The duration summary covers API
HTTP requests outside the probe paths, including rejected requests. Pool
wait measures checkout attempts, including new connection setup and timeouts.
The gauge reports checked-out connections on the API's instrumented pool.
The registry does not expose job series.

## Capture encryption

`crypto.py` holds the AES-256-GCM sealing, key wrapping and loading of
`NOINXTRACE_KEKS` or `NOINXTRACE_KEKS_FILE`. Its errors carry no key material or
captured text. See [encryption](../../../../docs/ENCRYPTION.md).
