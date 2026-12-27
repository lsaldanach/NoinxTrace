# Project status

[Roadmap](ROADMAP.md) · [Contributing](../CONTRIBUTING.md) · [Governance](../GOVERNANCE.md)

Snapshot on 2026-12-27. Live state is on GitHub. Run `python scripts/status.py` from the repository root for `main`, open pull requests with check results and ready issues. See the [scripts guide](../scripts/README.md).

| Item | State |
| --- | --- |
| Phase | Release readiness. The roadmap issues are closed, including the capacity report (NT-31), draft security review (NT-32) and SDK release pipeline (NT-33). The first release is pending. |
| Recent changes | The dashboard searches prompts and responses and lists recent evaluation runs. Datasets and regression runs work from [host commands](../scripts/README.md#evaluation-command). Accounts and roles are managed with [host commands](../apps/server/README.md#accounts-and-projects). A known browser keeps its own login budget. The credential filter covers more names and formats. Spans dated in the future are rejected, and provider calls that were not charged release their reservation. `init_from_env()` and `make admin` shorten the setup. The provider adapters are tested with [current client releases](../packages/sdk/noinxtrace/wrappers/README.md#tested-client-versions). |
| SDK compatibility | The base SDK supports Python 3.10. The LangChain and LiteLLM extras require Python 3.11 or later. See the [dependency alerts](RELEASE.md#dependency-alerts). |
| Local setup | The [Compose walkthrough](LOCAL-COMPOSE.md#verified-walkthrough) covered demo, seed, trace inspection, restart and failed-migration recovery. The [replica profile](OPERATIONS.md#test-stack) started and answered readiness checks. |

## Before the first release

The maintainer owns these items.

- Sign off the [security review](SECURITY-REVIEW.md#sign-off) for the release revision. It predates [later changes](SECURITY-REVIEW.md#changes-after-this-review).
- Complete the [owner setup](RELEASE.md#owner-setup-pending) and the pre-release steps in the [release checklist](RELEASE.md#release-checklist), including the dry run. Check the effective [GitHub repository settings](REPO-SETTINGS.md) and release protections in GitHub.
- Recheck the [dependency alerts](RELEASE.md#dependency-alerts) before the release.
