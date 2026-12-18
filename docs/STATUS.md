# Project status and coordinator handoff

[Roadmap](ROADMAP.md) · [Agent workflow](AGENT-WORKFLOW.md) · [Governance](../GOVERNANCE.md)

This page lets a coordinator resume work with no prior conversation. Live state is on GitHub. Run the status script first, then read this page for decisions and conventions that GitHub does not show.

## Resume in three steps

1. Run `python scripts/status.py` from the repository root. It prints `main`, open pull requests with check results, ready issues and anything not pushed. Run `python scripts/status.py --wait <PR or branch>` to block until a pushed change has finished its checks, instead of polling by hand.
2. Read the ready queue in the [roadmap](ROADMAP.md#how-to-sequence-work) and the brief comment on each ready issue.
3. Check the open decisions below before starting a wave.

## Snapshot

Update this section at the end of every wave. The script output wins if they disagree.

| Item | State |
| --- | --- |
| Phase | Foundations. Merged: NT-01–NT-05, NT-07, NT-08, NT-45, NT-46, CI (NT-04) and the status script. |
| Planning docs | Architecture D1–D8, contracts v1, threat model, operations, scaling, governance and agent workflow are on `main`. |
| Issues | NT-01 to NT-46. Issue numbers differ from NT IDs after NT-33: NT-34 is #41 and NT-46 is #53. |
| In progress | NT-10 (#10) SDK exporter, branch `nt-10-sdk-exporter`. NT-35 (#42) ingest keys, branch `nt-35-ingest-keys`. NT-34 (#41) in PR #62. |
| Next | NT-06 (#6) after NT-35. NT-09 (#9) after NT-06. NT-11 after NT-09. |
| CI | `ci.yml` on every PR: contracts and scripts, SDK on Python 3.10 and 3.13, server with PostgreSQL 16, web typecheck, build and header tests, `ci-ok`. PR #62 adds CodeQL, dependency review, Scorecard and workflow policy. |
| Dependency PRs | Dependabot PRs #37–#40 are open and unmerged. #39 and #40 are major upgrades and need a compatibility decision. #37 and #38 move ruff past the `<0.17` pin. |

## Waves

| Wave | Issues | Why together | Merge order |
| --- | --- | --- | --- |
| 1 | NT-04, NT-45, NT-46 and the status script | Separate paths. CI lets later waves verify on GitHub. | Status script, NT-45, NT-46, then NT-04 |
| 2 | NT-05, NT-07, NT-08 | Need CI. NT-08 needs NT-45 merged. NT-07 and NT-08 split SDK files. | NT-07, NT-08, NT-05 |
| 3 | NT-35, NT-34, NT-10 | Keys before access. Repository checks after CI. NT-10 needs NT-07 and NT-08. | Any order |
| 4 | NT-06, then NT-09 | Credentials before ingest. | NT-06, NT-09 |

Waves 1 and 2 are merged.

Later waves follow the roadmap dependencies.

## Coordinator conventions

- One issue, one branch `nt-XX-short-slug`, one pull request. Work in a separate worktree per branch.
- The coordinator writes the brief, reviews the diff, runs the gates in the [agent workflow](AGENT-WORKFLOW.md#gates-before-merge) and merges only with green checks.
- Commits are authored by the maintainer. No tool is listed as author or co-author. `scripts/status.py` reports co-author trailers on `main` and open branches.
- Agents never push, publish, change repository settings or call model providers. The coordinator pushes after review.
- Update the snapshot table and the wave table in the same pull request that changes them.

## Open decisions

| Decision | Owner | Status |
| --- | --- | --- |
| Enable private vulnerability reporting, the dependency graph, a ruleset on `main` (see [REPO-SETTINGS](REPO-SETTINGS.md) once PR #62 merges), Dependabot security updates and branch deletion on merge | Maintainer | Proposed. Not applied. The dependency review check in PR #62 fails until the dependency graph is on. |
| SDK transport | Coordinator | Decided: standard library `http.client` behind a pluggable transport; no runtime dependencies. |
| Accept or close the major dependency upgrades in #39 and #40 | Maintainer | Open |
| Reserve the `noinxtrace` package name on PyPI before advertising installation | Maintainer | Open, tracked by NT-33 |

## Running agents

Coding agents run first on the preferred model until its quota is spent, then on the fallback model. Each run gets the issue body, its brief comment and a fixed preamble (no network, no git history commands, no secrets, report at the end). Agents run without network, so the coordinator installs dependencies and resolves action SHAs before a run. When an agent reports a scope block, the coordinator records the decision in the brief and runs it again.

## Local tooling

Module checks use `uv`, Node from `apps/web/.nvmrc` and Python 3.10 or later. Database tests need a disposable PostgreSQL 16, for example from Docker. The contract verifier needs only the Python standard library.
