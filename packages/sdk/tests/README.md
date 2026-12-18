# SDK verification

**Planned module** · [Repository map](../../../docs/STRUCTURE.md)

Prove that callers keep control when telemetry is slow, interrupted or malformed.

## Planned contents

Contract fixtures, concurrency tests, transport doubles and a separate benchmark harness. `test_exporter.py` uses in-process transport doubles and a loopback HTTP server on `127.0.0.1` with a synthetic key.

## Review checkpoint

Exercise nested tasks, reused threads, overflow and shutdown deadlines. No live model keys.
