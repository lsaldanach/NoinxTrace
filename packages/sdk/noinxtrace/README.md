# Instrumentation

[Repository map](../../../docs/STRUCTURE.md)

The public API is small. The observation context owns span parentage, the
exporter owns network I/O and the schemas module owns wire compatibility.

## Observe calls locally

`__init__.py` exports `init()`, `observe()`, `log_event()` and the lifecycle
calls. `context.py` tracks the current span, `exporter.py` sends batches and
`wrappers/` holds the client adapters.

```python
from noinxtrace import init, log_event, observe
from noinxtrace.sink import InMemorySink

sink = InMemorySink()
init(sink)


@observe(kind="tool")
def operation():
    log_event("step completed")
    return 42


assert operation() == 42
assert sink.spans[0]["status"] == "success"
```

`@observe()` uses the function name by default and accepts an explicit label.
Use stable operation and event labels. A span records metadata and up to 32
named events. Errors contribute only their validated class name. Events outside
an active span, after it completes or above the cap are counted and dropped.

The default `InMemorySink` retains the most recent 1,024 completed spans per
instance. `init()` returns a fresh in-memory sink. `init(sink)` selects a custom
`Sink` with an `emit(span)` method for new traces. Descendants use their trace's
original sink. `emit` runs synchronously and may be called concurrently. Keep
it fast and thread-safe. A raised sink exception is counted and the caller's
return value, exception or cancellation is preserved.

## Capture policy

Use `noinxtrace.schemas.build_span` before enqueueing. Supply stable IDs,
timing and approved metadata labels. Pass only approved error identifiers for
`error_class` and `error_code`. The builder accepts event metadata as
`noinxtrace.schemas.SpanEvent` and rejects invalid metadata with a field-only
`ValueError`.

`noinxtrace.capture.CapturePolicy` defaults to metadata only. Use
`capture_input`, `capture_output`, `attribute_keys` and `event_attribute_keys`
to opt in independently. Each attribute allowlist selects exact top-level
keys. Nested values still pass through the same filters. Set `version` to
identify the applied policy snapshot.

The sanitizer inspects at most 1,024 nodes and keys per span. It accepts up to
eight nested capture containers and budgets 32 KiB of decoded UTF-8 text per
span, including metadata and keys. The exporter must enforce batch-wide wire
and decoded text limits separately. Oversized strings, unsupported objects,
cycles, invalid values and reserved keys are dropped. The sanitizer only
copies exact built-in types and drops common header and environment fields.

Key matching folds case and ignores underscores and hyphens. A value is masked
when its key contains `authorization`, `apikey`, `token`, `secret`,
`password`, `passwd`, `cookie`, `credential`, `privatekey` or `sessionid`.
Strings matching obvious bearer, Basic, key, token or private-key patterns, or
a URL with a password in its user information, are masked whole. A fully masked
value gets a `masked`
envelope. Partial capture can include `[masked]` placeholders and gets a
`truncated` envelope if values hit limits or are dropped. An unusable top-level
value gets `omitted`. Attributes contain only the surviving fields. Masking
lowers risk and is not a guarantee: free text and arbitrary keys can still
carry secrets that these patterns miss. Enable capture only for content
approved for telemetry.

Keep one `noinxtrace.capture.CaptureDiagnostics` per SDK instance and pass it
to `build_span`. On an unexpected sanitizer exception, the builder discards
all captured content in that span and increments `sanitizer_drops` once. The
counter carries only a number. Use it alongside delivery diagnostics.

## Export spans

```python
import os

from noinxtrace import BatchExporter, HttpTransport, init

transport = HttpTransport(
    "https://ingest.example.test/v1/ingest", os.environ["NOINXTRACE_INGEST_KEY"]
)
exporter = BatchExporter(transport)
init(exporter)
# ... run the application ...
exporter.shutdown(timeout=5.0)
```

`BatchExporter` is a `Sink`. `emit` encodes the span, applies the queue bounds
and returns without network I/O. It never blocks on the transport and never
raises into the observed call. A single daemon thread forms batches and sends
`POST /v1/ingest` requests. There is no disk spool and no delivery guarantee:
a span is lost on queue overflow, an unrecoverable response, an expired retry
budget or process exit before the final drain.

`ExporterConfig` bounds each stage. Defaults hold at most 2,048 spans and 4 MiB
in the queue, including the batch in flight. A span above 128 KiB encoded is
dropped. A batch holds at most 100 spans and 256 KiB of encoded spans, under
the contract's 1 MiB request and 512 KiB decoded text limits. A partial batch
is sent after 2 seconds. Each attempt has a 5 second timeout and each batch a
30 second delivery deadline and 4 attempts.

Outcomes follow the [contract](../../../docs/CONTRACTS.md#atomic-batch-outcomes).
Only an acknowledgement for the same batch ID with counts that sum to the batch
size releases spans. A 429, a 5xx, a timeout or a lost reply retries the
identical batch and span IDs with the same batch ID, after a jittered
exponential delay that honors a bounded `Retry-After`. A 401 or 403 suspends
export and drops queued spans. Other 4xx responses, redirects and malformed
success replies drop the batch without retrying. Redirects are never followed.

`HttpTransport` requires `https` unless the host is `localhost`, `127.0.0.1` or
`[::1]`. Pass `allow_insecure=True` to permit plain HTTP to another host. The
endpoint cannot carry credentials, a query or a fragment. The ingest key is sent
only in the `Authorization` header to the configured endpoint. It never appears
in `repr`, exceptions, logs or diagnostics, and the transport refuses pickling.
Load the key from the environment or a secret store, not from source.

`noinxtrace.flush(timeout)` and `noinxtrace.shutdown(timeout)` act on the
current sink and always return an `ExporterDiagnostics` snapshot, even for a
sink without them. They wait at most `timeout` seconds and never run on an observed call.
`shutdown` closes the exporter, drains, and counts what remains as dropped.
An `atexit` hook calls `shutdown` with `ExporterConfig.shutdown_timeout`
unless `flush_at_exit` is false. A forked child gets fresh locks, no queue and
no thread, and starts its own worker on first use. Spans it inherited count as
`dropped_fork`.

`ExporterDiagnostics` holds only counters and a short error code. Every
received span is pending, acknowledged or counted under one `dropped_*` field.
Calling `init` with a new sink does not shut down the previous exporter. Call
its `shutdown` first.

## Context and unsupported boundaries

Nested sync and async calls inherit the current trace, and async tasks inherit
their creation context. `asyncio.to_thread` already propagates that context. For
a `ThreadPoolExecutor`, use `submit_with_context(executor, fn, *args, **kwargs)`.
For a synchronous callable handed off separately, use `bind_context(fn)` at the
handoff. It captures the current context and uses a fresh copy per call, even
when several threads invoke the same bound callable concurrently.

A raw `threading.Thread` or a direct executor submission without context
inheritance starts a new trace. For raw threads, pass a bound target or use
Python's native inheritance where configured. Process boundaries need a
separate handoff. The helpers support threads in the same process, and copying
process memory with `fork` is outside the propagation contract. Decorating a
generator or async generator raises `TypeError` at decoration time.
