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
(`http.client` with `ssl.create_default_context()`, a TLS 1.2 minimum,
certificate and hostname verification, and explicit timeouts). The transport
is a small `Transport` protocol, so an optional transport built on another HTTP
client can be added later without changing the exporter.

To trust a private certificate authority, create a context with
`ssl.create_default_context(cafile="/path/to/private-ca.pem")`, set
`context.minimum_version = ssl.TLSVersion.TLSv1_2`, and pass it to
`HttpTransport` as `ssl_context=context`. A supplied context must require TLS
1.2 or newer and verify certificates and hostnames. The constructor raises
`ValueError` for settings that fall short. The transport uses the context as-is.
Keep its settings fixed while in use.

Plain HTTP is accepted only for `localhost`, `127.0.0.1` and `::1`, unless
`allow_insecure=True` is set (that emits a `RuntimeWarning`). See the
[instrumentation guide](noinxtrace/README.md#export-spans) for exporter limits
and retry behavior.

## Diagnostics

`noinxtrace.diagnostics()` reads an immutable `ExporterDiagnostics` snapshot
without draining the queue. `flush(timeout)` and `shutdown(timeout)` now
return that same type even with the default sink, where they previously
returned `None`. Sinks without an SDK exporter report zero delivery counters.

- Delivery counts belong to the current exporter. `dropped_queue_items` and
  `dropped_queue_bytes` count spans rejected by each limit. One span can hit
  both limits and still counts only once in `dropped_queue_full`.
- `dropped_sanitizer` counts spans whose captured content was discarded on a
  sanitizer failure. Their safe metadata can still be exported.
  `dropped_no_scope` counts events attempted without a current scope. These
  two counters are process-local and persist across calls to `init()`.
- `retries` counts scheduled retry attempts. The `failed_*` counters classify
  spans lost after a terminal delivery decision, such as `failed_rate_limited`
  or `failed_protocol`. They break down existing exporter drop totals.
  `suspended` indicates export was stopped by a 401 or 403. To resume, shut
  down that exporter and initialize a new one with valid credentials.

To opt in to warnings, configure a handler for the `noinxtrace` logger and
call `configure_warnings()` from `noinxtrace.diagnostics`. Warnings are
best-effort and emitted on a separate worker at most once per reason every 60
seconds per process. Each record contains a reason, the affected count and
the opaque request ID when a matching contract error supplied one. Warning
suppression has no effect on counters. Call `configure_warnings(False)` to
disable them. In a forked child, enable warnings again if needed.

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
