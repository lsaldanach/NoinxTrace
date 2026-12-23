# SDK verification

[Repository map](../../../docs/STRUCTURE.md)

Prove that callers keep control when telemetry is slow, interrupted or malformed.

## Test coverage

The suite covers wire schemas, context propagation, capture and sanitization, adapter doubles and exporter behavior. `test_exporter.py` uses in-process transport doubles and a loopback HTTP server on `127.0.0.1` with a synthetic key. Run the [SDK checks](../../../CONTRIBUTING.md#python-sdk) from `packages/sdk`. Capacity benchmarks live in the separate [load harness](../../../benchmarks/README.md).

## Review checkpoint

Exercise nested tasks, reused threads, overflow and shutdown deadlines. No live model keys.
