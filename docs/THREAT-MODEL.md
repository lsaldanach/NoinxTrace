# Security and privacy design

[Report a concern](../SECURITY.md) · [Contracts](CONTRACTS.md) · [Recovery](OPERATIONS.md) · [Scaling](SCALING.md)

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
| Stored prompt injection | Captured prompts and responses are attacker-controllable. In replay or model judging, frame them as quoted data. The judge gets no tools and no network. Validate its structured output against a strict schema. A verdict never changes permissions, grants, budgets or triggers an action. See [OWASP LLM01](https://genai.owasp.org/llm-top-10/). | Capture a span that says to approve itself, raise a budget or call a tool. Confirm the verdict is data only and no permission, job or call results from it. |
| Ingest key leaked from a client app | The key is write-only, scoped to one project, revocable and rate-limited. With it an attacker can only append junk. Per-key quotas, key and batch identifiers on stored spans and a purge by key or batch limit the damage. | Use a revoked key and an over-quota key. Purge by key and confirm other keys and projects are untouched. |
| Data poisoning of datasets and baselines | Ingested spans never enter a dataset automatically. Only an operator role creates a dataset revision from reviewed spans. A baseline is a fixed revision. | Ingest spans that mimic a dataset item. Confirm datasets and baselines stay unchanged until an operator acts. |
| Denial of service through expensive queries | Cap search term length, time window, page size, graph nodes and nesting depth. Set statement timeouts. Give each project a read concurrency share. | Run a wide-window search, a very long term and a deep graph. Confirm early rejection and that a quiet project stays responsive. |
| Denial of service through many tiny traces | Per-project and per-key limits on spans and traces per minute, a minimum useful batch policy, bounded work per request and backoff hints to the SDK. | Send many one-span batches and many one-span traces. Confirm shedding with a safe reason and no impact on another project. |

### Supply chain and repository

This project is public. Attackers can read every workflow and every issue. Treat the repository, the package name and the release pipeline as part of the attack surface.

| Risk | Required control | Verification |
| --- | --- | --- |
| Dependency confusion or typosquatting on the `noinxtrace` package name | Reserve the name on the package index before advertising installation, for example with a reviewed first release. Document the exact name and the official source. Consider reserving close variants. | Search the index for the name and common variants before each announcement. |
| Malicious or compromised dependency update | Commit lockfiles. Review dependency diffs and new transitive packages. Use a cooldown on automated update PRs, so brand-new releases wait before merge. [Dependabot options](https://docs.github.com/en/code-security/dependabot/working-with-dependabot/dependabot-options-reference) include a cooldown setting. Keep vendor SDKs optional. | A PR that adds a dependency shows the lockfile diff and a license and provenance note. |
| Compromised GitHub Action | Pin third-party actions by full commit SHA. Give the default token read-only permissions and raise them per job. Never use `pull_request_target` with a checkout of PR code, since it runs with repository secrets and a write token. See [GitHub Security Lab](https://securitylab.github.com/resources/github-actions-preventing-pwn-requests/). | Workflow lint in CI rejects unpinned actions and risky triggers. A fork PR cannot read a secret. |
| Tampered base image or build | Pin container base images by digest. Rebuild on a schedule to pick up fixes through a reviewed change. | The compose file and Dockerfiles reference digests. |
| Unverifiable release | Publish an SBOM and build provenance attestations with each release, and record artifact digests. See [SLSA](https://slsa.dev/) and [GitHub artifact attestations](https://docs.github.com/en/actions/security-guides/using-artifact-attestations-to-establish-provenance-for-builds). Publish through [Trusted Publishing](https://docs.pypi.org/trusted-publishers/) from a protected environment. | A consumer can verify the wheel digest and provenance against the tagged revision. |
| Secret committed to the repository | Keep [push protection](https://docs.github.com/en/code-security/secret-scanning/introduction/about-push-protection) and secret scanning on. Use only synthetic keys in fixtures. If a real secret leaks, revoke it first, then clean history. | Scan fixtures, examples and docs for key-shaped strings before each release. |
| Real customer traces in issues, screenshots or fixtures | Issue templates ask for synthetic data and warn against pasting traces. Maintainers remove sensitive content quickly and point the reporter to private reporting. Demo data is generated, never exported. | Review templates. Search fixtures and images for real identifiers. |
| Malicious PR changes workflows or ownership files | Require review from CODEOWNERS for `.github/`, release and security paths. Protect the default branch. Do not let a PR change CODEOWNERS or its own required checks without maintainer review. | A test PR touching `.github/workflows` cannot merge without the owner review. |

The package name check is a precondition for the first announcement. A pending Trusted Publisher configuration alone may not hold the name, so confirm how the index treats it before relying on it.

## Data path

- Generate one-time bootstrap access through a local operator channel. No shared default password. Use maintained password hashing and session libraries. Keep provider secrets in server-side secret storage. Scope and rotate ingest keys independently.
- Bind local services to loopback. For remote use require TLS, trusted proxy configuration, host validation and strict same-origin defaults. Use private no-store responses for protected views. Exclude payloads from reverse proxy logs, analytics, browser persistence and shared caches.
- Enforce a second server-side filter. Free text can still contain secrets after masking. Make captured fields, storage duration and external destination visible before consent. Disable replay of missing or non-approved content.
- Audit key changes, access changes, deletion, confirmations, dispatch and budget decisions using opaque IDs, times, actor, result and policy version. Exclude bodies, provider credentials, session IDs and raw exception strings.
- A search index, case, job result or backup can retain the same sensitive information as a trace. Apply the [lifecycle plan](OPERATIONS.md) to every copy.

## Review references

Use [OWASP authorization](https://cheatsheetseries.owasp.org/cheatsheets/Authorization_Cheat_Sheet.html), [logging exclusions](https://cheatsheetseries.owasp.org/cheatsheets/Logging_Cheat_Sheet.html) and [outbound request controls](https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Request_Forgery_Prevention_Cheat_Sheet.html) as review aids. The release review must cite observed behavior, remaining risks and the tested revision.
