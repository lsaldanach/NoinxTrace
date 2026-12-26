# SDK verification

[Repository map](../../../docs/STRUCTURE.md)

These tests check that callers keep control when telemetry is slow, interrupted or malformed.

## Test coverage

The suite covers wire schemas, context propagation, capture and sanitization, adapter doubles and exporter behavior. `test_exporter.py` uses in-process transport doubles and a loopback HTTP server on `127.0.0.1` with a synthetic key. `real_clients` runs the provider adapters with the `openai`, `anthropic` and `ollama` packages against a loopback server; a module is skipped when its package is not installed, which is the case for `openai` on Python 3.10. No test needs a live model key. Run the [SDK checks](../../../CONTRIBUTING.md#python-sdk) from `packages/sdk`. Capacity benchmarks live in the separate [load harness](../../../benchmarks/README.md).
