# Security boundary review

[Threat model](THREAT-MODEL.md) · [Report a concern](../SECURITY.md) · [Hardening](HARDENING.md)

Review of the trust boundaries in the integrated release candidate (NT-32). This report holds no exploit details. Report a suspected vulnerability privately, as [SECURITY.md](../SECURITY.md) describes.

**Status: draft.** An automated review asked for changes. They are made and were run again locally, and CI passed on the change before merge. No human has reviewed it.

## Revision

| | |
| --- | --- |
| Base revision | `0c2be64` plus the change that adds this report |
| Tested revision | `0c2be64` plus this change |
| Date of test run | 2026-12-22 |
| Environment | Windows 11; Python 3.12.16; PostgreSQL 16.2 on loopback; Node 24.19.0 |

All data is synthetic. Paid providers are replaced by local doubles. Nothing was deployed or published.

## Surface

- HTTP API: sign-in, ingest (JSON and optional OTLP), trace reads and search, metrics, datasets, regression runs, model judge, replay, ingest keys, trace deletion and the two anonymous probes.
- Separate processes: the evaluation runner and the operator commands.
- Dashboard: the Next.js application and its forwarding to the API.
- Outbound: one provider destination, used by replay and the judge.

## Checks

`boundaries` is `apps/server/tests/db/test_trust_boundaries_db.py`. Other paths are relative to `apps/server/tests/` unless they start with `apps/`. "Existing" suites are cited, not repeated.

| Boundary | New check (`boundaries`) | Existing coverage | Result |
| --- | --- | --- | --- |
| Permission matrix: every mounted route by anonymous, ingest key, member of another project, viewer, operator and admin. An unclassified route fails the test | `test_every_route_enforces_the_permission_matrix` | `test_authorization.py` (the policy table), `db/test_auth_http.py` (session and key routes) | Pass |
| Another project is indistinguishable from a missing one; search, listings and keys return nothing of it; it is not changed or charged | `test_another_project_looks_like_one_that_does_not_exist` | `db/test_auth_http.py`, `db/test_search_db.py`, `db/test_replay_db.py` | Pass |
| Deletion stays in its project, also when identifiers collide | `test_deleting_a_colliding_trace_leaves_the_other_project_intact` | `db/test_retention_db.py` | Pass |
| Separate runner and offline command; authorization lost before a claim | `test_the_separate_runner_and_the_cli_stay_inside_a_project` | `db/test_jobs_db.py`, `db/test_eval_runs_db.py`, `replicas/test_replicas.py` | Pass |
| Synthetic markers absent from application logs, error bodies and metrics | `test_synthetic_markers_stay_out_of_logs_errors_and_metrics` | `test_health_metrics.py`, `test_http_surfaces.py`, `db/test_encryption_db.py`, `db/test_auth_http.py`, `db/test_search_db.py` | Pass |
| Built web assets carry no server setting names, credential shapes, source maps or build-time markers | `apps/web/tests/built-assets.test.mjs` | none | Pass |
| No provider traffic unless the deployment configures it and the project approves it | `test_no_provider_traffic_without_configuration_and_project_approval` | `test_provider_gateway.py`, `db/test_judge_db.py`, `db/test_replay_db.py` | Pass |
| Session revocation, expiry and membership change | logout step of the matrix test | `db/test_auth_http.py` | Pass |
| Ingest key revocation takes effect on the next request | `test_state_changes_need_csrf_origin_bounded_bodies_and_a_live_key` | `db/test_auth_http.py`, `replicas/test_replicas.py` | Pass |
| CSRF token and Origin on every state-changing dashboard route | same test | `db/test_auth_http.py`, `test_http_surfaces.py` | Pass |
| Request body bound on every route that reads a body | same test | `test_ingest.py`, `test_search.py`, `db/test_replay_db.py` | Pass |
| Login, ingest, search and submission limits | none | `db/test_auth_http.py`, `replicas/test_replicas.py`, `test_search.py`, `db/test_eval_runs_db.py`, `db/test_replay_db.py` | Pass |
| Dashboard scope changes, sign-out and stale responses with two projects | none | `apps/web/tests/trace-explorer.test.mjs`, `evaluation-review.test.mjs`, `replay.test.mjs` | Pass |

## Results

Server, lint, script and workflow results are from the run after the review changes, on `0c2be64`. The web results are from the earlier run on `d4a236b`; no file under `apps/web` differs since.

| Run | Result |
| --- | --- |
| Server tests, all files, split over four independent databases, with `CI=1` | 1062 passed, 1 failed, none skipped |
| Web typecheck, production build with marker values, `npm test` | 44 passed |
| Ruff check and format | clean |
| Script and contract unit tests | 85 passed |
| Workflow policy check and its tests | no findings; 7 passed |
| Migration heads | one |
| CI on this change | [passed](https://github.com/lsaldanach/NoinxTrace/pull/101/checks) on `ce3c01d` |

The failure is `db/test_schema.py::test_ranges_and_optional_payloads`: the PostgreSQL build used here rejects a time zone name. This change touches neither that test nor the code it covers. The run had `NOINXTRACE_PG_BIN` set for the backup tests and the `otlp` extra installed.

The dashboard suites that drive a browser are skipped without Chromium, which is not a pass. In the run above Chromium was installed and they ran; none was skipped.

To see that the new checks detect faults, one protection at a time was removed in a temporary copy (a role check, project scoping, the CSRF check, key revocation, body bounds, project approval for replay, the runner's role check, deletion scoping), an unclassified route was added, and a marker and captured text were leaked on purpose. The matching test failed in each case. Where two layers enforce the same rule, both had to be removed.

The assertions added for the review were checked the same way on `0c2be64`: project scoping of the replay source, metrics, trace listing, search and key listing; a judge call that never reaches the provider; an unexpected fault that is not logged; project approval at replay confirmation; the answer of an unconfigured provider; a replay that is never sent; and the CSRF and Origin check on sign-out. Each of the eleven changes made its test fail.

## Review findings

The automated review found that the hardening guide did not match the routes the dashboard forwards, that some new checks could pass without reaching the protection they name, and that one coverage citation was wrong. The guide, its proxy example, the tests and this report were corrected. The new tests and the full server suite were then run again. An existing guide check still expected replay to be hidden by the proxy; it now expects the limited replay route. The proxy example itself was not run.

## How to run

The database tests need a disposable PostgreSQL 16 on loopback and `NOINXTRACE_TEST_DATABASE_URL`. Without it they are skipped, which is not a pass.

```sh
cd apps/server
uv run --locked pytest
cd ../web
npm ci --ignore-scripts && npm run build && npm test
```

The marker check is meaningful only when server-only settings are set, for the build, to values containing `SYNTHETIC-BUILD-MARKER`. The web job in CI sets them for its build step. Without them the marker scan passes without testing anything. The dashboard reads none of these settings today, so the scan is a guard against regression and not evidence about current behavior.

## Changes after this review

These changes touch reviewed boundaries and came later. They have their own tests, but they are not part of the evidence above. Include them in the review that precedes sign-off.

| Change | Where to look |
| --- | --- |
| Host commands for projects, accounts and roles, with protection of the last enabled administrator | [Accounts and projects](../apps/server/README.md#accounts-and-projects), `db/test_accounts_db.py` |
| Signed device cookie that gives a known browser its own login budget | [Dashboard sessions](../apps/server/app/core/README.md#dashboard-sessions), `test_device_cookie.py`, `db/test_auth_http.py` |
| Wider credential filter in the SDK and the search projection | [Capture policy](../packages/sdk/noinxtrace/README.md#capture-policy), `scripts/test_masking_parity.py` |
| Rejection of spans dated more than 24 hours ahead, and expiry of stored ones | [Contracts](CONTRACTS.md), `db/test_retention_db.py` |
| Zero-spend settlement of provider calls that cannot have been charged | [Failed calls](PROVIDERS.md#failed-calls), `db/test_replay_db.py`, `db/test_judge_db.py` |
| SDK export configured from environment variables | [Export spans](../packages/sdk/noinxtrace/README.md#export-spans), `packages/sdk/tests/test_environment.py` |
| Lists of datasets, revisions and evaluation runs, and the dashboard rule that refuses writes on the run list path | [Dataset and run lists](CONTRACTS.md#dataset-and-run-lists), `db/test_datasets_db.py`, `db/test_eval_runs_db.py`, `apps/web/tests/evaluation-review.test.mjs` |
| Prompt and response search in the dashboard | [Dashboard routes](../apps/web/src/app/README.md), `apps/web/tests/trace-explorer.test.mjs` |
| Host command for datasets and regression runs, and the session client it shares with the key command | [Evaluation command](../scripts/README.md#evaluation-command), `scripts/test_evaluation.py`, `scripts/test_local_api.py` |

## Not covered

- Server and proxy access logs. The tests call the application directly. [HARDENING.md](HARDENING.md) describes their settings.
- A deployed stack: TLS, reverse proxy, firewall, containers and host permissions.
- Active testing (fuzzing, load or penetration testing) and dependency vulnerability scanning. Update: [fuzzing harnesses](../apps/server/fuzz/README.md) were added later; this note is not part of the reviewed evidence.
- A real provider. The network is refused or replaced in every test.

## Residual risk

- The host administrator and database operator are trusted. A compromised host can read stored content. See [THREAT-MODEL.md](THREAT-MODEL.md) and [ENCRYPTION.md](ENCRYPTION.md).
- Credential filtering of search and replay text lowers risk and is not a guarantee.
- Not every route that reads a request body puts its own time limit on reading it. The recommended reverse proxy settings ([HARDENING.md](HARDENING.md)) cover this; a deployment without them does not have that protection.
- Login limits use the connection address, which the dashboard hop hides ([HARDENING.md](HARDENING.md)). Update: browsers that signed in before now have their own budget; new ones still share it.
- Reliability defects known from recovery testing: while PostgreSQL is down, some reads answer `500` instead of `503`; an evaluation run accepted just before an outage can stay `running` long after recovery ([capacity report](CAPACITY.md#findings)). Update: NT-48 has since corrected the `500` on reads; this note is not part of the reviewed evidence.

## Controls added after the review

- Dataset writes enforce [project quotas](CONTRACTS.md#dataset-revisions) of 100 stored datasets and 1,000 stored revisions under the project lifecycle lock. Retention can free capacity.
- The schema owner can list and [settle uncertain provider jobs](PROVIDERS.md#uncertain-jobs), including dispatches with leases at least one hour past expiry. Applying a settlement fences the expired lease, records verified spend and releases the unused reservation in one transaction. Provider evidence is still required.

## Sign-off

| | |
| --- | --- |
| Independent reviewer | automated read-only review, separate from the author; no human reviewer |
| Reviewed revision | `d4a236b` plus this change before the review changes |
| Findings reported privately | yes; changes requested |
| Fixes retested at revision | `0c2be64` plus this change, locally |
| Decision and date | pending a human decision |
