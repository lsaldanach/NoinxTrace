# Security and privacy design

[Report a concern](../SECURITY.md) · [Contracts](CONTRACTS.md) · [Recovery](OPERATIONS.md) · [Scaling](SCALING.md) · [Boundary review](SECURITY-REVIEW.md)

**Status** — This page states the controls the design requires. It is not by itself evidence that each one is in place: some are implemented and tested in this repository, some depend on the operator, and some wait for release setup that is still pending. The [boundary review](SECURITY-REVIEW.md) records what was checked and still awaits a human sign-off. Verify the controls against the revision you deploy. The host administrator and database operator are trusted. A compromised host can read stored content. Separate deployments are preferable for mutually distrustful operators.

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

Server-owned configuration restricts model destinations, maximum quotas and bootstrap access. Host-level egress policy stays under host operator control. The runner revalidates the stored grant before dispatch. Revocation blocks the next request and queued dispatch. A request already sent may still complete.

## Abuse cases and verification

| Boundary and risk | Required control | Negative test with synthetic data |
| --- | --- | --- |
| SDK captures credentials or private prompts | Metadata only by default, allowlisted capture, recursive filtering and byte limits before enqueue. Drop unsafe values on sanitizer errors. | Plant unique markers in nested fields, headers and exceptions. Inspect queue, transport, logs and UI. |
| Oversized or forged batch | Authenticate before decoding. Enforce the [v1 wire limits](CONTRACTS.md#representation-and-validation), cap work per project and globally, validate all fields and parameterize queries. | Send oversized, conflicting and mixed-scope fixtures to a disposable local API. Confirm no partial writes. |
| Cross-project access | Resolve server scope for queries, joins, cursors, metrics, job results and search projections. Composite references and deny-by-default actions. | Reuse IDs in projects A and B and test both directions before and after revocation. |
| Browser session theft or cross-site mutation | Rotate session IDs, enforce inactivity and absolute expiry, HttpOnly and SameSite cookies, Secure over HTTPS, CSRF proof and origin checks. Limit login attempts. A signed device cookie gives a browser that signed in before its own login budget, so shared limits spent by others do not lock it out; it never authenticates. | Attempt a stale or foreign-origin action and navigate back after logout. |
| Stored markup or tool payload | Render escaped text. Block executable markup, remote loads and automatic tool execution. Restrict CSP and framing. | Include synthetic markup and links in every inspection view and observe zero unsolicited requests. |
| Replay sends content to an unintended service | Use server-owned provider IDs, HTTPS by default, validated destinations and resolved addresses, egress restrictions and disabled redirects. Local model endpoints require an explicit host operator exception. | Reject arbitrary URLs, metadata targets, changed destinations and redirect responses using a controlled transport. |
| Duplicate spend or judge manipulation | Require preview confirmation for replay and opt-in for judging. Enforce per-job and project ceilings, a global concurrency cap and durable intent. Disable hidden provider retries. Keep uncertain dispatches reserved pending [reconciliation](CONTRACTS.md#durable-work). Validate judge output with a strict schema. | Concurrent submissions, hostile instructions, ambiguous replies and expired grants must not trigger an extra call. |
| A judge verdict is steered or reused as a gate | Send a server-owned rubric apart from one JSON document of untrusted values, offer no tools, accept only the bounded verdict schema and keep verdicts out of release decisions. Refuse a new send for a case whose earlier send is unresolved. | Injected text, a malformed reply, an exhausted budget and a lost response with a local fake: no extra call, no permission or budget change and an unchanged run verdict. |
| Untrusted PR receives release access | Read-only checks, verified action SHAs, isolated builds, protected publish context and digest verification. | Confirm a fork or changed artifact cannot publish. |
| Stored prompt injection | Treat captured text as untrusted input to replays and judges. Frame it as quoted data. The runner sends the approved request to the configured destination. Give the model no tools or independent network access. Treat the validated verdict as data with no authority to act. See [OWASP LLM01](https://genai.owasp.org/llm-top-10/). | Capture a span that asks to raise a budget or call a tool. Confirm that the verdict triggers no permission change, job or extra call. |
| Ingest key leaked from a client app | Scope each key to ingestion for one project. Enforce revocation and per-key quotas. Consider purge by key or batch in NT-29. Require Project admin permission for purge and preserve v1 span deduplication. | Confirm that revoked keys receive `401` and over-quota keys receive `429`. If purge by key or batch is added, confirm scope and prevent retries from restoring purged spans. |
| Data poisoning of datasets and baselines | Require an Operator or Project admin to create an immutable dataset revision from reviewed cases. Bind a run to a fixed baseline. | Ingest spans that mimic a dataset item. Confirm that ingestion alone changes neither datasets nor baselines. |
| Denial of service through expensive queries | Cap search term length, time window, page size, graph nodes and nesting depth. Set statement timeouts. Give each project a read concurrency share: search allows 2 in flight per project across all replicas, takes the share only after authorization and answers `429 rate_limited` with `Retry-After: 1` before any query. Reject search terms the parser reduces to no word. | Run a wide-window search, a very long term and a deep graph. Confirm early rejection and that a quiet project stays responsive. Hold a project's share and confirm `429` for it, normal answers for another project and `404` (never `429`) for a stranger. |
| Denial of service through many tiny traces | Accept valid one-span batches within quota. Bound work per request and use shared project and key quotas. Return `429 rate_limited` with backoff guidance when quota is exhausted. | Confirm that one-span batches succeed within quota. Send many small batches and verify rate limiting while another project stays within its measured operating envelope. |

### Supply chain and repository

This project is public. Attackers can read every workflow and every issue. Treat the repository, the package name and the release pipeline as part of the attack surface.

| Risk | Required control | Verification |
| --- | --- | --- |
| Dependency confusion or typosquatting on the `noinxtrace` package name | Reserve the name on the package index before advertising installation, for example with a reviewed first release. Document the exact name and the official source. Consider reserving close variants. | Search the index for the name and common variants before each announcement. |
| Malicious or compromised dependency update | Commit lockfiles. Review dependency diffs and new transitive packages. Use the [configured cooldown](../.github/dependabot.yml) for automated version updates. Triage urgent security updates promptly. Keep provider SDKs optional. | A PR that adds a dependency shows the lockfile diff and a license and provenance note. |
| Compromised GitHub Action | Pin third-party actions by full commit SHA. Give PR checks read-only permissions. Keep secrets and elevated permissions in jobs that run only trusted code. See [GitHub Security Lab](https://securitylab.github.com/resources/github-actions-preventing-pwn-requests/). | The [workflow policy check](../.github/workflows/workflow-policy.yml) flags unpinned actions and risky triggers. A fork PR cannot read a secret. |
| Tampered base image or build | Pin container base images by digest. Rebuild on a schedule to pick up fixes through a reviewed change. | The compose file and Dockerfiles reference digests. |
| Unverifiable release | The [publishing workflow](../.github/workflows/publish-pypi.yml) builds once, records SHA-256 digests, checks them before upload and uses [Trusted Publishing](https://docs.pypi.org/trusted-publishers/), with the publish action's default [PyPI attestations](https://docs.pypi.org/attestations/) left on. Nothing has been released, and the protected environment and trusted publisher are not configured. **No SBOM is produced yet** ([release checklist](RELEASE.md#release-checklist)). | At the first release, compare the digests on PyPI with the build log and check the attestation against this repository and workflow. |
| Secret committed to the repository | Keep [push protection](https://docs.github.com/en/code-security/secret-scanning/introduction/about-push-protection) and secret scanning on. Use only synthetic keys in fixtures. If a real secret leaks, revoke it first, then clean history. | Scan fixtures, examples and docs for key-shaped strings before each release. |
| Real customer traces in issues, screenshots or fixtures | Issue templates ask for synthetic data and warn against pasting traces. Maintainers remove sensitive content quickly and point the reporter to private reporting. Demo data is generated, never exported. | Review templates. Search fixtures and images for real identifiers. |
| Malicious PR changes workflows or ownership files | Require review from CODEOWNERS for `.github/`, release and security paths. Protect the default branch. Do not let a PR change CODEOWNERS or its own required checks without maintainer review. | A test PR touching `.github/workflows` cannot merge without the owner review. |

Verify package control before advertising installation, as required by [Operations](OPERATIONS.md#maintaining-the-project).

## Data path

- Generate one-time bootstrap access through a local operator channel. No shared default password. Use maintained password hashing and session libraries. Keep provider secrets in server-side secret storage. Scope and rotate ingest keys independently.
- Bind local services to loopback. For remote use require TLS, trusted proxy configuration, host validation and strict same-origin defaults. Use private no-store responses for protected views. Exclude payloads from proxy access logs, analytics, browser persistence and shared caches. Restrict access to diagnostic logs and limit retention ([operator hardening guide](HARDENING.md)).
- Enforce a second server-side filter. Free text can still contain secrets after masking. Make captured fields, storage duration and external destination visible before consent. Disable replay of missing or non-approved content.
- Audit key changes, access changes, deletion, confirmations, dispatch and budget decisions using opaque IDs, times, actor, result and policy version. Exclude bodies, provider credentials, session IDs and raw exception strings.
- [Optional encryption of captured content](ENCRYPTION.md) protects a database copy taken without the operator key. It does not protect a compromised host with the key loaded, metadata (names of spans and events, provider, model, error codes and identifiers), text a user submits as synthetic cases or candidate outputs, sizes, timing or copies made before activation.
- A search index, case, job result or backup can retain the same sensitive information as a trace. Apply the [lifecycle plan](OPERATIONS.md) to every copy.
- Search projection limits ([details](../apps/server/app/read/README.md#known-limits)). The server-side credential filter skips values under credential-named keys and credential-shaped strings, and extracts text only for a project that opted in; it lowers risk and is not a guarantee. The GIN index is global, not project-scoped: it is bounded by the 2 s statement timeout, the time window, the page size and the per-project concurrency share, and a composite `btree_gin` index is deferred to avoid an extension. `set-search --disable` deletes the projected rows but not the span fingerprint (a SHA-256 of the submitted span), and the purge leaves dead tuples until `VACUUM` and the text in backups until they expire. Operators keep PostgreSQL `log_min_messages` at `warning` or higher and do not log statement parameters.

## Review references

Use [OWASP authorization](https://cheatsheetseries.owasp.org/cheatsheets/Authorization_Cheat_Sheet.html), [logging exclusions](https://cheatsheetseries.owasp.org/cheatsheets/Logging_Cheat_Sheet.html) and [outbound request controls](https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Request_Forgery_Prevention_Cheat_Sheet.html) as review aids. The release review must cite observed behavior, remaining risks and the tested revision.
