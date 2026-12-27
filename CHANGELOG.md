# Changelog

All notable changes to this project are recorded here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). The project will follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html) once a first release exists.

There are no releases yet. Everything below is unreleased.

## [Unreleased]

### Added

- `scripts/evaluation.py` and `make dataset`, `make revision`, `make eval` and `make budget` to create datasets and run regressions from the host, with a synthetic example and documented exit statuses.
- Prompt and response search in the dashboard trace explorer, with snippets, further pages and opening a hit at its span. Terms stay in the request body and in memory. The dashboard forwards `POST /v1/traces/search` by its own rewrite.
- Read-only, paged lists of a project's datasets, the revisions of a dataset and its evaluation runs. The Evaluations page lists recent runs, so reviewing one no longer needs pasted IDs. The dashboard forwards only the run list and refuses other methods on its path.
- Host commands to create projects and accounts, set and remove roles, disable and enable accounts, and list them. The last enabled administrator of a project cannot be removed, demoted or disabled.
- `make admin`, `make ps`, `make test-server`, `make help` and a `KEY_FILE` option for `make key`, with a shorter path from clone to first trace in the guides.
- `noinxtrace.init_from_env()` configures export from `NOINXTRACE_ENDPOINT` and `NOINXTRACE_INGEST_KEY` or `NOINXTRACE_INGEST_KEY_FILE`.
- Coverage-guided [fuzzing](apps/server/fuzz/README.md) with Atheris of ingestion, OTLP, the search credential filter, request parsers, the bounded regex and SDK capture filtering, run by a workflow that is not a required check.
- Project limits of 100 datasets and 1,000 dataset revisions. A write at the limit returns `429 rate_limited`.
- Owner commands `uncertain-jobs` and `settle-job`, which record the verified charge of a replay or judge request with an unknown outcome and release the rest of its reservation.
- Schema-owner commands to list projects and configure replay, judging, USD budgets and versioned token prices, with an optional file-backed provider key for Compose.
- Local ingest key management with `make key` and a getting-started guide for sending and inspecting your first agent trace.
- A reproducible check of startup ingest reads. During the paced runs, elevated `spans` index reads fell after the first autoanalyze and `traces` sequential reads cleared after the second (NT-51).
- v1 ingestion contracts: JSON Schemas for spans, batches, acknowledgements and errors, with synthetic fixtures and a contract check in `docs/contracts/` (NT-01).
- Independent Python workspaces for the SDK (`packages/sdk`) and the server (`apps/server`), each with its own `pyproject.toml`, lockfile and tests (NT-02).
- Dashboard shell in `apps/web` using Next.js, React and Tailwind CSS, bound to loopback in development (NT-03).
- Planning documents: roadmap, architecture decisions, repository map, proposed contracts, threat model and operations plan in `docs/`.
- Regression runs: immutable runs against dataset revisions with frozen evaluator settings, explicit baselines, per-case results, a verdict and an offline `regress` command with distinct exit statuses (NT-26).
- Opt-in model judge for one case of a regression run, with a versioned rubric, per-project model approval, project budget, strict verdict schema and advisory results only (NT-27). Adds schema revision `0013_judge`.
- API replicas: ingest quotas and concurrency limits shared through PostgreSQL, one project limited to a quarter of the ingest in-flight limit, a separate evaluation runner process, an optional replica Compose file and replica tests (NT-40). Adds schema revision `0011_ingest_quota`.
- Retention and deletion: per-project expiry run by an operator command, trace deletion for project admins, markers that stop late or restored data from returning, and a restore procedure that reapplies deletions (NT-29). Upgrading deletes nothing. Adds schema revision `0012_retention`.
- Recovery rehearsal: a tested backup, isolated restore and failed-upgrade path, the owner commands `quarantine-outbound` and `revoke-key` for a restored copy, and candidate backup rotation and recovery objectives (NT-30). Quarantine holds replay and judge work and turns both off. Also keeps the function revocations of the migrations in place after a restore.
- Optional per-project encryption of captured input and output with an operator-held key: activation of existing data, rotation of both keys, and keyed ingest fingerprints (NT-42). Encrypted projects have no text search, replay or captured dataset cases, and activation deletes those copies. Adds schema revision `0014_encryption` and the `cryptography` dependency.
- Load harness in `benchmarks/` and a first single-machine capacity report for SDK overhead, mixed server load and database recovery (NT-31).
- Partitioning experiment in `benchmarks/partitioning/` and decision D9: `spans` stays one table with its btree time index (NT-41). No schema change.
- Contributor guides: `README.md`, `CONTRIBUTING.md` and `SECURITY.md`.
- Issue templates for bugs and feature proposals, and a pull request template.
- Apache 2.0 license.
- Governance and repository files: `CODE_OF_CONDUCT.md`, `GOVERNANCE.md`, `SUPPORT.md`, this changelog, `.github/CODEOWNERS`, Dependabot configuration, issue template configuration and a task template.
- Integrated trust boundary suite over every API route, two projects and every role, a scan of the built web assets, and a draft [security boundary review](docs/SECURITY-REVIEW.md) (NT-32). The hardening guide now lists the replay and evaluation-review routes the dashboard forwards, and its proxy example limits replay requests.
- SDK release preparation: a publishing workflow with a manual dry run, a wheel and sdist check with digests, the license file inside the SDK distributions, and a [release checklist and support policy](docs/RELEASE.md) (NT-33). Nothing is published and the registry setup is pending.

### Changed

- The SDK and the server search filter mask more credential names and token formats, signed URLs, cookie headers, Slack webhooks, payment card numbers and national ID keys. Short names such as `pin` or `auth` match only as whole words, and a boolean or null value is no longer masked or rejected because of its key. Masking is still not a guarantee.
- The provider adapters are tested with the real client packages against a local server and document their ranges: `openai>=1,<4` (previously `<2`), `anthropic>=0.26,<3` and `ollama>=0.4,<0.7`.
- `make` without a target lists the targets instead of starting the stack. Use `make up`.
- The dashboard no longer includes the fixture preview page at `/traces/states`, and it has an icon.
- The SDK package declares keywords, classifiers and project URLs.
- Contribution rules, shared-file rules and issue labels are documented in `CONTRIBUTING.md`. `GOVERNANCE.md` states how changes are reviewed and merged while there is one maintainer.
- The threat model states that its controls are requirements rather than proof, and that releases have no SBOM yet. The release checklist lists it.
- Dependabot also proposes updates for the images in the Compose file, without PostgreSQL major versions.
- The dashboard builds and runs on Node.js 26 LTS with TypeScript 7. The server image installs uvicorn from the lockfile, with hashes.
- CI starts the Compose stack and checks the API, the dashboard and the container users. Lint adds the ruff `B` and `S` rules.
- Contributor setup, repository map, support and security policies describe the working project. Issue forms require a synthetic-data confirmation, and `docs/README.md` indexes every guide.
- Recorded the verified local Compose walkthrough and replica startup, with a workaround for exhausted Docker address pools.
- Dropped the unique constraint on `spans` that repeated its primary key; deduplication is unchanged (NT-50). Adds schema revision `0015_drop_span_unique`; upgrading locks `spans`, so stop writers first.

### Fixed

- Replay and judge calls that cannot have been charged (not sent, or refused with 401, 403, 404 or 429) fail with zero spend instead of holding their reservation.
- Ingestion rejects spans that start more than 24 hours ahead of the server clock (`422 invalid_batch`), and trace retention expires stored traces dated in the future once their last span is older than the policy.
- Request and pool wait metrics use a high-resolution clock, so short durations are no longer recorded as zero on Windows.
- `make test` builds the server test target again: the tests could not find `docs/` inside the image. CI now runs it.
- An evaluation run retries after its lease expires when the database becomes unavailable during scoring, instead of ending as `error` at the first attempt (NT-49).
- The API writes its security events (logins, throttling and ingest key changes with their actor) to the container output; no handler printed them before. The Compose files cap the size of container logs.
- An address blocked for too many logins no longer adds failures to accounts.
- Credential filters in the SDK and the server also match quoted keys such as `{"password": "..."}`. The SDK filter now covers `DB_PASSWORD=...` and common provider token prefixes too.
- The span graph stays light when the operating system uses dark mode, so its labels remain readable.
- An evaluation run interrupted by a process or database stop now reaches a final state, which is `error` after three lost attempts, as long as a runner is up: the runner inside the API scans stored jobs at start and every 5 seconds (NT-49).
- The scoring allowance of a run starts when a thread takes it, so waiting behind other runs no longer ends it as `error` (NT-49).
- An unreachable or restarting database now gets `503 temporarily_unavailable` instead of `500`, without `Retry-After` when a paid send, ingest key issuance or rotation, or dataset creation may have succeeded. Ingest routes answer `500` for constraint and programming errors (NT-48).

### Security

- A browser that signed in before has its own login budget through a signed device cookie, so failed attempts by others no longer lock it out. Login responses send two `Set-Cookie` headers, with the session cookie first.
- The SDK also masks values under `passwd`, `credential`, private key and session ID keys, URL passwords, `Basic` credentials and `rk_` keys, and search text filtering now drops URL passwords that have no user name. Masking lowers risk and is not a guarantee.
- An interrupted sign-out now locks every dashboard tab until it is confirmed or the session is checked again.
- Prompt and evaluation comparisons show bidirectional control characters instead of applying them silently.
- Disabled the unused Next.js image optimizer, set process limits on the Compose services, and tightened the workflow policy check.
- Pinned the Python, uv and Node base images by digest, with weekly Dependabot updates.
- The `langchain` extra of the SDK requires Python 3.11 or later, so it no longer installs `orjson` releases with open advisories on Python 3.10.
- Documented the security policy and threat model before any runnable stack exists. See [SECURITY.md](SECURITY.md) and [docs/THREAT-MODEL.md](docs/THREAT-MODEL.md).
