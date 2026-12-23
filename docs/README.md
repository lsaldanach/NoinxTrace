# Documentation

## Use NoinxTrace

- [Getting started](GETTING-STARTED.md) sends a first trace from Python to the dashboard.
- [Python SDK](../packages/sdk/README.md) covers instrumentation, capture policy and exporter lifecycle.
- [Examples](../examples/README.md) runs offline examples and seeds two synthetic projects.
- [Support](../SUPPORT.md) explains where to ask questions and report defects.

## Operate a deployment

- [Local Compose](LOCAL-COMPOSE.md) starts, verifies and recovers the local stack.
- [Operations](OPERATIONS.md) covers monitoring, retention, backup and recovery.
- [Operator hardening](HARDENING.md) covers TLS, network boundaries and private credentials.
- [Encryption](ENCRYPTION.md) explains how to enable and operate captured-content encryption.
- [Provider setup](PROVIDERS.md) configures replay and the optional model judge.
- [OpenTelemetry ingestion](INTEGRATIONS-OTLP.md) configures the optional OTLP/HTTP adapter.
- [Scaling](SCALING.md) describes the single-host and replica deployment paths.
- [Capacity report](CAPACITY.md) records benchmark results and their limits.
- [Security policy](../SECURITY.md) explains scope and private reporting.

## Contribute

- [Contributing](../CONTRIBUTING.md) lists prerequisites, CI commands and the pull request process.
- [Repository map](STRUCTURE.md) shows where to work and which paths need coordination.
- [Delivery roadmap](ROADMAP.md) records the original milestones and release gates.
- [Project status](STATUS.md) records a dated handoff and points to live issue and PR state.
- [Task handoff](../AGENTS.md) lists the checks and evidence expected for scoped work.
- [Task coordination](AGENT-WORKFLOW.md) covers ownership, labels and review gates.
- [Governance](../GOVERNANCE.md) defines decision, review and release authority.
- [Code of conduct](../CODE_OF_CONDUCT.md) sets community expectations.
- [Release checklist](RELEASE.md) covers SDK compatibility, publishing and support.
- [Repository settings](REPO-SETTINGS.md) records branch protection and release settings to verify.

## Reference

- [Architecture](ARCHITECTURE.md) explains system boundaries and design decisions.
- [v1 contracts](CONTRACTS.md) defines the HTTP wire format, errors and durable work behavior.
- [Threat model](THREAT-MODEL.md) defines trust boundaries and security controls.
- [Security boundary review](SECURITY-REVIEW.md) records the integrated review and remaining sign-off.
- [License](../LICENSE) contains the Apache 2.0 terms.
