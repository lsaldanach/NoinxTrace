# Python SDK

[Repository map](../../docs/STRUCTURE.md)

Capture spans without waiting for a server response. The package must run independently of FastAPI and the dashboard.

## Bootstrap

The installable `noinxtrace` package currently has no runtime dependencies. The
supported development baseline is CPython 3.12. The package declares Python
3.10 or later. CPython 3.10 is a compatibility target and has reached
[upstream end of life](https://devguide.python.org/versions/). Use a maintained
Python version for deployments.

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) 0.14.0.
From the repository root, run the following commands. The SDK has its own
`uv.lock` and `.venv`.

```sh
cd packages/sdk
uv sync --locked --no-editable --python 3.12
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync pytest
```

Repeat the checks with `--python 3.10` on the sync command to verify the
compatibility floor. For a runtime-only check, go to a directory outside the
checkout and replace `/path/to/checkout` with the absolute repository path:

```sh
uv sync --project "/path/to/checkout/packages/sdk" --locked --no-dev --no-editable --python 3.10
uv run --project "/path/to/checkout/packages/sdk" --no-sync python -I -c "from importlib.metadata import requires; import noinxtrace; assert not requires('noinxtrace'); print(noinxtrace.__file__)"
```

This sync uses the SDK's project environment and removes its development tools.
Run the development sync again to restore them.

## Capture policy

The span builder defaults to metadata only. Opt in separately to input,
output, span attributes and event attributes. See the
[capture policy](noinxtrace/README.md#capture-policy) for limits, masking and
diagnostics before enqueue.

## Exporter

`noinxtrace.BatchExporter` is a sink that queues completed spans and sends them
in batches from one background daemon thread. The SDK has zero runtime
dependencies: the default `HttpTransport` uses only the standard library
(`http.client` with `ssl.create_default_context()`, certificate and hostname
verification on, and explicit timeouts). The transport is a small `Transport`
protocol, so an optional transport built on another HTTP client can be added
later without changing the exporter. Pass `ssl_context=` to `HttpTransport`
to trust a private certificate authority. Plain HTTP is accepted only for
`localhost`, `127.0.0.1` and `::1`, unless `allow_insecure=True` is set (that
emits a `RuntimeWarning`). See the
[instrumentation guide](noinxtrace/README.md#export-spans) for limits,
retries, lifecycle and diagnostics.

## Context and unsupported boundaries

Use `init()` to select a local sink, `@observe()` to trace sync and async
functions, and `log_event()` to record named events on the current span.
Async tasks and `asyncio.to_thread` inherit context. Use `submit_with_context()`
for explicit thread-pool submissions or `bind_context()` for a synchronous
callable handed to another thread. A raw thread without native inheritance
starts a new trace. New processes need a separate handoff. Generator and async
generator decoration raises `TypeError` immediately. See the
[instrumentation guide](noinxtrace/README.md) for the sink API and examples.

## Review checkpoint

Test against an in-memory sink first. A disabled or failing exporter must preserve application results, exceptions and cancellation.
