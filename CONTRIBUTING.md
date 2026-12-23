# Contributing to NoinxTrace

This is the planning phase. Design feedback is welcome. Implementation starts when maintainers open the relevant milestone for development. A ready label describes dependencies only.

1. Pick one [issue](https://github.com/lsaldanach/NoinxTrace/issues) and confirm its prerequisites. Look for an existing claim or PR. State the intended paths, contract changes and verification plan before starting.
2. Use one short-lived branch and one focused PR per issue. Coordinate edits to shared schemas, lockfiles, migrations and workflow files. Rebase or merge current main before final checks. Never overwrite another contributor's work.
3. Keep tests local and deterministic. Use synthetic examples and fake providers. A task assignment does not authorize spending, publishing, deployment or access to private systems.
4. Link the issue, map each acceptance criterion to evidence and describe residual risks, migration and rollback. Mark unrun checks explicitly. Update the module guide when real commands become available.
5. Request independent review for credentials, permissions, captured content, outgoing calls, release privileges and data migrations. Authors should not approve their own sensitive changes. A maintainer decides when to merge.

## Parallel work

See the [agent workflow](docs/AGENT-WORKFLOW.md) for coordination and [governance](GOVERNANCE.md) for project roles.

The coordinator verifies blockers, allocates one owner per issue and records shared-file ownership. After a prerequisite merges, check its actual contract and tests before changing dependent labels. If a dependency changes, pause affected tasks and update both issues. Use [the roadmap](docs/ROADMAP.md) for stable IDs.

For assisted contributions, review every change and confirm that it can be shared publicly. Never include private prompts, account details, local paths or unreviewed external content.

Releasing the SDK follows the [release checklist](docs/RELEASE.md). A contribution or task assignment does not authorize publishing.

## Review standard

- Correctness includes failure, cancellation, concurrency and compatibility behavior where relevant.
- Check access across two synthetic projects, bounded resource use and safe diagnostics for changed boundaries.
- Changes to persistent data need fresh-install, upgrade and recovery evidence. UI changes need keyboard and narrow-screen checks.
- Use [private reporting](SECURITY.md) for suspected vulnerabilities. Keep discussion respectful and technical. The project uses the [Apache 2.0 license](LICENSE).
