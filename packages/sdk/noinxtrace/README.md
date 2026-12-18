# Instrumentation

[Repository map](../../../docs/STRUCTURE.md)

Keep the public API small. The observation context owns parentage, the exporter owns network I/O and the schema owns wire compatibility.

## Observe calls locally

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

## Review checkpoint

Sanitize before enqueueing and bound both bytes and item count when adding capture and export.
