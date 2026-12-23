# Security policy

NoinxTrace is a development preview available from source. Security fixes go to `main` only until the first release. See the [release guide](docs/RELEASE.md#compatibility) for the proposed SDK support policy.

## Reporting a concern

Please keep suspected vulnerabilities, credentials, customer traces and exploit details out of public issues, pull requests and screenshots.

[Report a vulnerability privately on GitHub](https://github.com/lsaldanach/NoinxTrace/security/advisories/new).

Privately include the affected revision, impact, minimal synthetic reproduction and suggested mitigation if known. Revoke exposed credentials at their source. Do not test other people's installations.

## Scope

Report failures of the boundaries in the [threat model](docs/THREAT-MODEL.md), including unauthorized project access, session or permission bypasses, unintended exposure of secrets or captured content, browser code execution from stored values, unauthorized provider calls or spend, resource-limit bypasses, and compromise of build or release integrity.

Expected access by a trusted host administrator or database operator is outside scope. Operator choices such as exposing a local stack, enabling capture of approved content or keeping a database copy where an operator can read it are covered by the [operator hardening guide](docs/HARDENING.md) and [encryption guide](docs/ENCRYPTION.md). A documented limit or ordinary defect without security impact belongs in [public support](SUPPORT.md).

## Maintainer response

Maintainers use the private advisory to review the report in isolation and may ask for clarification. For confirmed issues, they identify affected revisions, prepare a fix and regression test, seek independent review and coordinate disclosure with the reporter. Mitigations and affected revisions are published when it is safe to do so.
