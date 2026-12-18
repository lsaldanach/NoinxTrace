# Security and privacy design

[Report a concern](../SECURITY.md) · [Contracts](CONTRACTS.md) · [Recovery](OPERATIONS.md)

**Planned controls** — Verify these against the integrated release candidate. The host administrator and database operator are trusted. A compromised host can read stored content. Separate deployments are preferable for mutually distrustful operators.

## Project access

A principal may belong to multiple projects. Resolve the active membership on each request. An ingest key identifies only one project. A browser session cannot submit SDK batches. Anonymous access is limited to sign-in and minimal health status.

| Action | Ingest key | Viewer | Operator | Project admin |
| --- | --- | --- | --- | --- |
| Append spans | Yes | — | — | — |
| Read authorized trace and run summaries | — | Yes | Yes | Yes |
| Read approved message content | — | — | By policy | By policy |
| Create datasets and run local checks | — | — | Yes | Yes |
| Request replay or paid judge | — | — | Explicit grant | Explicit grant |
| Revoke keys, manage members, purge data | — | — | — | Yes |

Server-owned configuration restricts model destinations, maximum quotas and bootstrap access. A project administrator cannot expand host-level egress policy. The runner acts on a stored, revalidated grant. Revocation blocks future access and queued dispatch. In-flight requests cannot be recalled.

## Abuse cases and verification

| Boundary and risk | Required control | Negative test with synthetic data |
| --- | --- | --- |
| SDK captures credentials or private prompts | Metadata only by default, allowlisted capture, recursive filtering and byte limits before enqueue. Drop unsafe values on sanitizer errors. | Plant unique markers in nested fields, headers and exceptions. Inspect queue, transport, logs and UI. |
| Oversized or forged batch | Authenticate early, cap work per project and globally, validate all fields and parameterize queries. | Send oversized, conflicting and mixed-scope fixtures to a disposable local API. Confirm no partial writes. |
| Cross-project access | Resolve server scope for queries, joins, cursors, metrics, job results and search projections. Composite references and deny-by-default actions. | Reuse IDs in projects A and B and test both directions before and after revocation. |
| Browser session theft or cross-site mutation | Rotate session IDs, enforce inactivity and absolute expiry, HttpOnly and SameSite cookies, Secure over HTTPS, CSRF proof and origin checks. Limit login attempts. | Attempt a stale or foreign-origin action and navigate back after logout. |
| Stored markup or tool payload | Render escaped text. Block executable markup, remote loads and automatic tool execution. Restrict CSP and framing. | Include synthetic markup and links in every inspection view and observe zero unsolicited requests. |
| Replay sends content to an unintended service | Server-owned provider IDs, HTTPS by default, validated destinations and resolved addresses, egress restrictions and redirects disabled. Local Ollama requires a specific operator-configured exception. | Reject arbitrary URLs, metadata targets, changed destinations and redirect responses using a controlled transport. |
| Duplicate spend or judge manipulation | Per-job and project ceilings, global concurrency cap, preview confirmation, durable intent, strict judge schema and no tools. | Concurrent submissions, hostile instructions, ambiguous replies and expired grants must not trigger an extra call. |
| Untrusted PR receives release access | Read-only checks, verified action SHAs, isolated builds, protected publish context and digest verification. | Confirm a fork or changed artifact cannot publish. |

## Data path

- Generate one-time bootstrap access through a local operator channel. No shared default password. Use maintained password hashing and session libraries. Keep provider secrets in server-side secret storage. Scope and rotate ingest keys independently.
- Bind local services to loopback. For remote use require TLS, trusted proxy configuration, host validation and strict same-origin defaults. Use private no-store responses for protected views. Exclude payloads from reverse proxy logs, analytics, browser persistence and shared caches.
- Enforce a second server-side filter. Free text can still contain secrets after masking. Make captured fields, storage duration and external destination visible before consent. Disable replay of missing or non-approved content.
- Audit key changes, access changes, deletion, confirmations, dispatch and budget decisions using opaque IDs, times, actor, result and policy version. Exclude bodies, provider credentials, session IDs and raw exception strings.
- A search index, case, job result or backup can retain the same sensitive information as a trace. Apply the [lifecycle plan](OPERATIONS.md) to every copy.

## Review references

Use [OWASP authorization](https://cheatsheetseries.owasp.org/cheatsheets/Authorization_Cheat_Sheet.html), [logging exclusions](https://cheatsheetseries.owasp.org/cheatsheets/Logging_Cheat_Sheet.html) and [outbound request controls](https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Request_Forgery_Prevention_Cheat_Sheet.html) as review aids. The release review must cite observed behavior, remaining risks and the tested revision.
