# Project status and coordinator handoff

[Roadmap](ROADMAP.md) · [Agent workflow](AGENT-WORKFLOW.md) · [Governance](../GOVERNANCE.md)

This page lets a coordinator resume work with no prior conversation. Live state is on GitHub. Run the status script first, then read this page for decisions and conventions that GitHub does not show.

## Resume in three steps

1. Run `python scripts/status.py` from the repository root. It prints `main`, open pull requests with check results, ready issues and anything not pushed. Run `python scripts/status.py --wait <PR or branch>` to block until a pushed change has finished its checks, instead of polling by hand.
2. Read the [current wave](#waves) and the brief on each issue. The [roadmap](ROADMAP.md#how-to-sequence-work) records the original dependencies.
3. Check the open decisions below before starting a wave.

## Snapshot

Snapshot on 2026-12-23. Use the status script for current issue and PR state.

| Item | State |
| --- | --- |
| Phase | Release readiness. The roadmap issues are closed, including the capacity report (NT-31), draft security review (NT-32) and SDK release pipeline (NT-33). The first release is pending. |
| Recent changes | NT-48 answers `503` on every route while PostgreSQL is unavailable. NT-49 recovers interrupted evaluation runs. NT-50 removes the duplicate span index in schema revision `0015_drop_span_unique`. NT-51 measured the planner statistics of a new installation. |
| SDK compatibility | The base SDK supports Python 3.10. The LangChain and LiteLLM extras require Python 3.11 or later. See the [dependency alerts](RELEASE.md#dependency-alerts). |
| Local setup | The [Compose walkthrough](LOCAL-COMPOSE.md#verified-walkthrough) covered demo, seed, trace inspection, restart and failed-migration recovery. The [replica profile](OPERATIONS.md#test-stack) started and answered readiness checks. |

## Waves

No wave is open. The last one closed NT-48 to NT-51: database outages, interrupted evaluations, the duplicate span index and planner statistics after installing.

## Coordinator conventions

- One issue, one branch `nt-XX-short-slug`, one pull request. Work in a separate worktree per branch.
- The coordinator writes the brief, reviews the diff, runs the gates in the [agent workflow](AGENT-WORKFLOW.md#gates-before-merge) and merges only with green checks.
- Commits are authored by the maintainer. No tool is listed as author or co-author. `scripts/status.py` reports co-author trailers on `main` and open branches.
- Agents never push, publish, change repository settings or call model providers. The coordinator pushes after review.
- Update the snapshot table and the wave table in the same pull request that changes them.

## Open decisions

The maintainer owns these items before the first release.

- Sign off the [security review](SECURITY-REVIEW.md#sign-off) for the release revision.
- Complete the [owner setup](RELEASE.md#owner-setup-pending) and the pre-release steps in the [release checklist](RELEASE.md#release-checklist), including the dry run. Check the effective [GitHub repository settings](REPO-SETTINGS.md) and release protections in GitHub.
- Review Dependabot PRs #37–#40 and record the decisions. Recheck the [dependency alerts](RELEASE.md#dependency-alerts).

## Running agents

Coding agents run first on the preferred model until its quota is spent, then on the fallback model. Each run gets the issue body, its brief comment and a fixed preamble (no network, no git history commands, no secrets, report at the end). Agents run without network, so the coordinator installs dependencies and resolves action SHAs before a run. When an agent reports a scope block, the coordinator records the decision in the brief and runs it again.

## Local tooling

Module checks use `uv`, Node from `apps/web/.nvmrc` and Python 3.10 or later. Database tests need a disposable PostgreSQL 16, for example from Docker. The contract verifier needs only the Python standard library.
