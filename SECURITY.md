# Security policy

NoinxTrace is a development preview available from source. There are no supported production releases yet.

## Reporting a concern

Please keep suspected vulnerabilities, credentials, customer traces and exploit details out of public issues, pull requests and screenshots.

Use **Report a vulnerability** under [Security](https://github.com/lsaldanach/NoinxTrace/security) if the private option is available. Otherwise request a private contact from the maintainer using a neutral message without technical details. Wait for a verified private channel before sending any sensitive material.

Privately include the affected revision, impact, minimal synthetic reproduction and suggested mitigation if known. Revoke exposed credentials at their source. Do not test other people's installations.

## Maintainer response

Confirm scope in isolation, identify affected versions, prepare a fix and regression test, review independently and coordinate disclosure with the reporter. Publish mitigations and affected versions once safe. Define a supported-version matrix before the first release; the [release guide](docs/RELEASE.md#compatibility) holds the SDK proposal.

The [threat model](docs/THREAT-MODEL.md) describes security boundaries and controls. See the [operator hardening guide](docs/HARDENING.md) for deployment-specific checks.
