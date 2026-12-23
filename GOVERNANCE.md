# Governance

NoinxTrace is a small open-source project. This page explains who decides what and how changes reach `main`. It supports [CONTRIBUTING.md](CONTRIBUTING.md).

## Roles

There is currently one maintainer.

| Role | Who | Can do |
| --- | --- | --- |
| Maintainer | Listed in [CODEOWNERS](.github/CODEOWNERS) | Merge, release, manage labels and settings, accept architecture decisions. |
| Reviewer | A contributor trusted by a maintainer for a module | Review and approve changes. Cannot merge unless also a maintainer. |
| Contributor | Anyone who opens an issue or pull request | Propose, discuss and submit changes. |

## Decisions

- **Small changes** need passing checks and maintainer approval. See [merging and releasing](#merging-and-releasing) for the maintainer's own pull requests.
- **Architecture changes** need an issue first. Record the decision as a short note in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) with context, options considered, decision, consequences and date. The same pull request may carry the note and the code when the issue is clear.
- **Contract changes** (`docs/contracts/`, wire versions, error meanings) follow the architecture process and need a compatibility note.
- **Disagreements** are settled in the issue. If there is no agreement, the maintainer decides and records the reason.

## Merging and releasing

- Only a maintainer merges to `main` and creates tags or releases.
- Changes reach `main` through a pull request, and required checks must pass before merge.
- The [branch ruleset](docs/REPO-SETTINGS.md#protect-main) asks for one approving code owner review. GitHub does not let authors approve their own pull requests, so the maintainer can use the administrator bypass for that review rule on their own pull requests. The bypass is not meant for failing or missing checks, although GitHub does not limit it to the review rule.
- Independent review of security-sensitive changes is requested when a second reviewer is available. It becomes required once there is more than one maintainer, and then nobody merges their own security-sensitive change without it.
- Security-sensitive means credentials, permissions, project scoping, captured content, outbound calls, workflows, release privileges, migrations and dependencies. Issues carry `review:security` when this applies.
- A release needs a separate decision after the checks in the [roadmap](docs/ROADMAP.md). Publishing to a package index needs a protected release context.

## Assisted contributions

Tools may help write code, tests and documentation. The rules are the same as for any contribution.

- Authorship and accountability belong to the person who submits the change.
- Review every change yourself before submitting it.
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
