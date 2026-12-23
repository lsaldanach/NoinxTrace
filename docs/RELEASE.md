# SDK release and support

[Roadmap](ROADMAP.md) · [Security policy](../SECURITY.md) · [Security review](SECURITY-REVIEW.md) · [Changelog](../CHANGELOG.md)

How a release of the `noinxtrace` Python SDK is prepared, and what support it gets. Nothing has been released. The API, dashboard and database have no published packages or images.

## Release pipeline

[`publish-pypi.yml`](../.github/workflows/publish-pypi.yml) runs when a GitHub Release is published.

1. `build` requires the tagged commit to be on `main`, builds once, runs [`check_distribution.py`](../scripts/check_distribution.py) and records SHA-256 digests. The check requires the tag to be `v` plus a final `X.Y.Z` version other than `0.0.0`, and a changelog section for it.
2. `verify` checks the digests, installs the wheel and the sdist in clean environments on Python 3.10 and 3.13, and runs [`smoke_distribution.py`](../scripts/smoke_distribution.py).
3. `publish` runs in the `pypi` environment, checks the digests of the same files and uploads them with PyPI trusted publishing. It has no checkout and no stored token. It waits for approval **only if** that environment has required reviewers. The environment does not exist yet (checked 2026-12-22). Without its protection, the job would publish with no approval once the PyPI trusted publisher exists.

CI also builds and inspects both distributions on pull requests.

**Dry run.** Start the workflow manually (**Actions → Publish SDK → Run workflow**). It runs `build` and `verify` and skips `publish`. It does not exercise the OIDC exchange, the environment approval or the upload, which can only be observed on a real release. Manual runs are available once the workflow is on the default branch.

## What the controls prove

| Claim | Evidence | Limit |
| --- | --- | --- |
| Pull requests, including from forks, do not start the workflow | Trigger list, checked by [`test_publish_workflow.py`](../.github/scripts/fixtures/test_publish_workflow.py) | Describes the file on the revision tested |
| Dry runs, prereleases, fork repositories and refs other than `v*` tags skip `publish` | The same test evaluates the job condition against synthetic events | It is not GitHub's expression engine, and nothing runs |
| `v` tags only | The condition uses `startsWith`, which ignores case, so `V1.0.0` passes it | `build` rejects it: the tag must be exactly `v` plus the version |
| Publishing needs approval and an allowed tag | GitHub environment rules | **Not configured.** Cannot be tested from the repository |
| PyPI accepts uploads only from this repository, workflow and environment | PyPI trusted publisher | **Not configured** |

A release runs the workflow file of the tagged commit. Someone with write access could tag a commit whose copy of the workflow drops the conditions above. The required reviewer, the tag ruleset and the trusted publisher are the controls outside that file. The approver must confirm that the commit is on `main` before approving.

## Owner setup (pending)

None of these steps is done. Complete them **in this order and before publishing the first GitHub Release**. GitHub creates a missing environment on first use, without any protection.

- [ ] Secure the PyPI and GitHub accounts with two-factor authentication. Create no PyPI API token for this project.
- [ ] Confirm that `main` is protected as [repository settings](REPO-SETTINGS.md#protect-main) describes: pull request, approval, code owner review, required checks, no force push or deletion. `build` trusts whatever is on `main`. An active ruleset named `Protect main` existed on 2026-12-22; its rules were not inspected, and the documented owner bypass applies to it.
- [ ] Create the GitHub environment `pypi` with required reviewers, deployment restricted to tags matching `v*`, and administrator bypass disabled. With a single maintainer, **Prevent self-review** would block every release; leaving it off means the approval is not independent.
- [ ] Add a tag ruleset that limits who can create, move or delete `v*` tags.
- [ ] Confirm the right to the `noinxtrace` name. PyPI had no project of that name on 2026-12-22; that reserves nothing.
- [ ] Only after the environment is protected: in PyPI, add a trusted publisher with owner `lsaldanach`, repository `NoinxTrace`, workflow `publish-pypi.yml` and environment `pypi`. A pending publisher does not reserve the name until the first upload.

## Release checklist

Copy this into the release issue.

- [ ] Owner setup above is complete and was rechecked.
- [ ] A human has signed off [SECURITY-REVIEW.md](SECURITY-REVIEW.md) for the release revision. **This signature is pending**: the report is a draft reviewed only by automation.
- [ ] The dependency alerts below have a recorded decision.
- [ ] `version` in `packages/sdk/pyproject.toml` is the new `X.Y.Z`, and `uv lock` was run in `packages/sdk` and `packages/sdk/compat/lowest`. A version already uploaded to PyPI cannot be reused.
- [ ] `CHANGELOG.md` has a `## [X.Y.Z]` section with the date, incompatible changes and the tested API commit.
- [ ] `LICENSE` and `packages/sdk/LICENSE` match (tested), and new third-party code or files have compatible terms.
- [ ] The package description renders acceptably on PyPI. [The SDK guide](../packages/sdk/README.md) is used as is, and its repository-relative links will not work there.
- [ ] CI is green on the release commit on `main`, including the SDK to API test in [Compatibility](#compatibility) with no skips.
- [ ] A dry run on that commit passed.
- [ ] Publish the GitHub Release with tag `vX.Y.Z` (lowercase `v`), not marked as a prerelease. Check the commit, then approve the `pypi` deployment.
- [ ] Compare the digests on PyPI with the `build` log, then install the published version in a clean environment.

## Compatibility

The SDK sends ingestion [contract v1](CONTRACTS.md#ingestion) (`schema_version: 1`) to `POST /v1/ingest`. The API rejects any other major with `422 unsupported_schema_version`; the SDK does not retry that answer and counts the lost spans. Readers may ignore fields added to the acknowledgement.

| Evidence | What it covers |
| --- | --- |
| `packages/sdk/tests/test_schemas.py` | SDK spans against the contract verifier |
| `apps/server/tests/test_ingest.py`, `tests/db/test_ingest_db.py` | The API against the contract fixtures |
| `apps/server/tests/db/test_offline_demo.py` | SDK to API to PostgreSQL, at one repository revision. Needs a test database |
| `scripts/smoke_distribution.py` | A batch from the installed distribution against the contract verifier |

Supported: an SDK release with an API built from the commit named in its changelog section. Combinations of different revisions have not been tested. The API has no release numbers, so identify it by commit.

## Python versions

The package declares Python 3.10 or later with no upper bound. CI tests 3.10 and 3.13, and 3.12 is the development baseline. Newer versions install but are untested. Python 3.10 has reached upstream end of life and is kept as a compatibility target.

The base package has no runtime dependencies. The `langchain` extra supports the versions listed in the [compatibility matrix](../packages/sdk/README.md#compatibility-matrix). The `litellm` extra requires Python 3.11 or later.

## Dependency alerts

On 2026-12-22 the repository had open alerts, including a critical one, for `orjson` 3.13.0 in `packages/sdk/uv.lock`, with no patched version listed. Recheck the repository's Security tab before each release.

- orjson is not a dependency of the base package and is not named in the published metadata.
- The lockfile resolves it only for Python 3.10, through `langsmith` and `langgraph-sdk`, which the `langchain` extra pulls in. The releases locked for newer Python versions use a different JSON library.
- The lockfile is not published, but a Python 3.10 user who installs `noinxtrace[langchain]` can still receive an affected orjson. The development environment on Python 3.10 installs it too.

Decide before the first release: limit the `langchain` extra to Python 3.11 or later, as `litellm` is, or ship with a documented warning.

## Support

Proposed until the owner approves it with the first release.

- Fixes go into a new release on top of the latest one. Older releases get no backports.
- Before 1.0.0, a minor release may change interfaces. The changelog says how.
- Questions and defects go through [SUPPORT.md](../SUPPORT.md), vulnerabilities through [SECURITY.md](../SECURITY.md).
- There is no response or fix time commitment, and no paid or hosted support.
- A Python version or framework release can be dropped in a new minor release, noted in the changelog.

## Yank and rollback

PyPI never accepts the same file name twice, so a bad release is fixed forward.

1. [Yank](https://docs.pypi.org/project-management/yanking/) the version in PyPI and give a reason. Installers then skip it unless it is pinned exactly. Do not delete it.
2. Tell users to pin the last good version. There is none for the first release: tell them to uninstall or wait for the fix.
3. Mark the GitHub Release as bad. Keep its tag.
4. Fix, raise the patch version and release through the same pipeline.

The SDK keeps no stored data, so rolling it back needs no migration. If the upload itself may be unauthorized, also remove the trusted publisher in PyPI, review repository access and follow the [security policy](../SECURITY.md) before publishing again.
