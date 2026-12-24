# Repository settings

[Maintaining the project](OPERATIONS.md#maintaining-the-project) · [Governance](../GOVERNANCE.md) · [Security reporting](../SECURITY.md)

## Protect main

A repository administrator configures an **Active** branch ruleset under **Settings → Rules → Rulesets → New branch ruleset**. Target `main` only.

- Enable **Require a pull request before merging**. Set **Required approvals** to `1`, enable **Require review from Code Owners**, dismiss stale approvals when new commits are pushed, and enable **Require approval of the most recent reviewable push**. Keep the sensitive paths in [CODEOWNERS](../.github/CODEOWNERS) assigned to maintainers with write access.
- Enable **Require status checks to pass**. Select checks from GitHub Actions after they have reported on a PR. Enable **Require branches to be up to date before merging**, so checks run against the current `main`.
- Enable **Block force pushes** and **Restrict deletions**.

| Required check | Purpose |
| --- | --- |
| `ci-ok` | The NT-04 gate requires `contracts`, both `python-sdk` matrix jobs, `python-server`, `web` and `compose` to succeed. |
| `workflow-policy` | Checks action pins, permissions declarations, and triggers. |
| `dependency-review` | Reviews dependency changes and fails on known vulnerabilities at moderate severity or higher. |
| `CodeQL (python)` | Completes Python code scanning analysis. |
| `CodeQL (javascript-typescript)` | Completes JavaScript and TypeScript code scanning analysis. |

The NT-04 jobs inherit `contents: read` from their workflow. New workflows declare permissions at both levels. Scorecard runs after pushes to `main` and on a weekly schedule, so leave it out of the required PR checks. The fuzzing workflow runs only for some paths and on a schedule; it is not a required check.

GitHub prevents authors from approving their own PRs. While the repository owner is the sole administrator, add **Repository admin** as the sole bypass actor and select **For pull requests only** (`bypass_mode: pull_request`). Keep PRs mandatory for the owner. If additional accounts receive that role, remove the role bypass to keep it from expanding to those accounts. A bypass actor can skip every rule in the ruleset, including required checks. [Governance](../GOVERNANCE.md#merging-and-releasing) limits its use to the review rule and describes the review of security-sensitive changes.

## Release environment

The SDK publishing job needs a protected `pypi` environment and a `v*` tag ruleset. See the pending [owner setup](RELEASE.md#owner-setup-pending).

## Enable security features

Configure these features in **Settings → Advanced Security** with repository administrator access.

| Feature | Setting or verification field |
| --- | --- |
| Private vulnerability reporting | Enable **Private vulnerability reporting**. `GET /repos/{owner}/{repo}/private-vulnerability-reporting` returns `enabled`. |
| Dependency graph | Enable **Dependency graph** so dependency review can compare PR dependencies. |
| Dependabot alerts | Enable **Dependabot alerts**. `GET /repos/{owner}/{repo}/vulnerability-alerts` returns `204` when enabled. Weekly version update groups are defined in [Dependabot configuration](../.github/dependabot.yml). |
| Secret scanning | Enable **Secret scanning**. Check `security_and_analysis.secret_scanning.status` in `GET /repos/{owner}/{repo}`. |
| Push protection | Enable **Push protection** under **Secret scanning**. Check `security_and_analysis.secret_scanning_push_protection.status` in `GET /repos/{owner}/{repo}`. |
| Code scanning | Use CodeQL advanced setup with the checked-in [workflow](../.github/workflows/codeql.yml). Disable CodeQL default setup before switching to the custom workflow. |

## Record verification

Run the local checks from the repository root.

```sh
python -B .github/scripts/check_workflows.py .github/workflows
python -B .github/scripts/check_workflows.py .github/scripts/fixtures
python -B -m unittest discover -s .github/scripts/fixtures -v
python -B -m unittest discover -s docs/contracts -v
```

Expect zero findings for the repository workflows and one finding per fixture. The checker reads workflow text. Use block mappings for jobs and permissions, block sequences for steps, and a trailing version tag comment on each pinned `uses` line. The checker accepts block mappings, event names, and lists for `on`. It rejects unsupported syntax in the inspected fields.

Use LF or CRLF line endings. The checker rejects bare CR, U+0085, U+2028 and U+2029 anywhere in a workflow. The `pull_request_target` and `workflow_run` triggers are forbidden. Grant `write` permissions only to jobs that need them.

The workflow policy runs from the PR checkout. Changes to the checker, its workflow and job permissions are security-sensitive. Check any CodeQL alerts separately from the analysis job status.

Once the ruleset is active, record the output of these read-only commands in the PR. Use the ruleset ID from the first response and include the relevant rules, target and enforcement from the second. Review the output before sharing it.

```sh
gh api repos/lsaldanach/NoinxTrace/rulesets
gh api repos/lsaldanach/NoinxTrace/rulesets/RULESET_ID
```

Link the PR check runs and a Scorecard run from `main`. Confirm that CodeQL and Scorecard upload results to code scanning. Request independent review of the workflows, checker and ruleset evidence when a second reviewer is available, as [governance](../GOVERNANCE.md#merging-and-releasing) describes.
