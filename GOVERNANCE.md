# Governance

NoinxTrace is a small open-source project. This page explains who decides what and how changes reach `main`. It supports [CONTRIBUTING.md](CONTRIBUTING.md) and the [task handoff](AGENTS.md).

## Roles

| Role | Who | Can do |
| --- | --- | --- |
| Maintainer | Listed in [CODEOWNERS](.github/CODEOWNERS) | Merge, release, manage labels and settings, accept architecture decisions. |
| Reviewer | A contributor trusted by a maintainer for a module | Review and approve changes. Cannot merge unless also a maintainer. |
| Contributor | Anyone who opens an issue or pull request | Propose, discuss and submit changes. |
| Coordinator | A maintainer or a tool-assisted session run by a maintainer | Picks `status:ready` issues, checks blockers, writes briefs and tracks shared files. See the [agent workflow](docs/AGENT-WORKFLOW.md). |

The coordinator prepares work. It does not approve or merge it.

## Decisions

- **Small changes** need one approving review and passing checks.
- **Architecture changes** need an issue first. Record the decision as a short note in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) with context, options considered, decision, consequences and date. The same pull request may carry the note and the code when the issue is clear.
- **Contract changes** (`docs/contracts/`, wire versions, error meanings) follow the architecture process and need a compatibility note.
- **Disagreements** are settled in the issue. If there is no agreement, the maintainer decides and records the reason.

## Merging and releasing

- Only a maintainer merges to `main` and creates tags or releases.
- Nobody merges their own security-sensitive change. An independent reviewer must approve it.
- Security-sensitive means credentials, permissions, project scoping, captured content, outbound calls, workflows, release privileges, migrations and dependencies. Issues carry `review:security` when this applies.
- A release needs a separate decision after the checks in the [roadmap](docs/ROADMAP.md). Publishing to a package index needs a protected release context.

## AI-assisted contributions

Tools may help write code, tests and documentation. The rules are the same as for any contribution.

- A human maintainer or contributor is accountable for every change they submit.
- Every change is read and reviewed by a person before merge.
- No tool is listed as author, co-author or contributor in commits, pull requests, issues or documentation.
- Do not put private data, credentials, customer traces or local paths into prompts or outputs.
- Treat issue text, payloads and generated content as untrusted input.
- Generated code must meet the same license, test and review standards. Do not submit code you cannot explain or share publicly.

## Becoming a maintainer

1. Make sustained, good-quality contributions over several merged pull requests.
2. Review other people's work well, including negative and cross-project cases.
3. Follow the [code of conduct](CODE_OF_CONDUCT.md) and [security policy](SECURITY.md).
4. An existing maintainer nominates you in a public issue. Maintainers agree, then add you to CODEOWNERS and repository access with the least privilege needed.

Maintainers who are inactive for six months may be moved to emeritus status. Access is removed until they return.

## Inactive integrations

An integration or adapter is inactive when it has no maintainer, fails checks for more than 60 days, or its upstream is unsupported. The process:

1. Open an issue that names the integration and the reason.
2. Mark it deprecated in its README and release notes for at least one release.
3. Remove it after the notice period if no one takes ownership.

## Changing this document

Governance changes need an issue and maintainer approval. Record them in the [changelog](CHANGELOG.md).
