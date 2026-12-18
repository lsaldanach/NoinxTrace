# Python SDK

**Planned module** · [Repository map](../../docs/STRUCTURE.md)

Capture spans without waiting for a server response. The package must run independently of FastAPI and the dashboard.

## Planned contents

`pyproject.toml`, `noinxtrace/` and `tests/`.

## Review checkpoint

Test against an in-memory sink first. A disabled or failing exporter must preserve application results, exceptions and cancellation.
