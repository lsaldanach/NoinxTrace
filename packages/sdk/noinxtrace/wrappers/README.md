# Provider adapters

[Repository map](../../../../docs/STRUCTURE.md)

## OpenAI

| Client | Instrumented surface |
| --- | --- |
| `openai>=1,<2` | `OpenAI.chat.completions.create` and `AsyncOpenAI.chat.completions.create`, including `stream=True` with sync or async iteration, context managers and explicit `close()` or `aclose()` |

The adapter uses the v1 client interface through duck typing. The SDK has no
OpenAI dependency. Local tests use doubles for that interface. Instrumentation
covers Chat Completions `create` only. Responses, `chat.completions.stream`,
raw-response helpers and clients returned by `with_options()` are outside that
surface. Wrap each configured client view you want instrumented.

```python
from noinxtrace.wrappers.openai import wrap_openai

client = wrap_openai(configured_client)
result = client.chat.completions.create(model=model, messages=messages)
```

The wrapper leaves the configured client intact. Keep using the original object
for uninstrumented calls. Wrapping an existing adapter returns the same view
with its original capture policy. The adapter forwards arguments unchanged and
uses the current SDK sink and parent trace when the call begins.

Spans default to metadata only. Pass `policy=CapturePolicy(capture_input=True,
capture_output=True)` from `noinxtrace.capture` to opt in to either field.
Capture projects supported message roles and plain text from message
dictionaries. The adapter joins multipart text with spaces and masks the whole
captured message content when it detects a credential pattern, including across
text parts. Audio, images, tool payloads, other request options and client
configuration stay outside telemetry. Use reusable message lists or tuples for
input capture. The adapter forwards other iterables without reading them for
telemetry. The shared sanitizer applies size limits and masks common credential
patterns. Enable capture only for approved text.

Reported `prompt_tokens` and `completion_tokens` map to `input_tokens` and
`output_tokens`. Missing or invalid counts stay absent. The adapter prefers a
valid reported model identifier when available and keeps a valid requested
identifier otherwise. To receive usage chunks, callers can request
`stream_options={"include_usage": True}` where the provider supports it.

A fully consumed stream completes the span successfully. A close before
exhaustion records `cancelled`. An SDK task cancellation records `cancelled`
and provider failures record `error`. The adapter preserves the original
exception and records its class only. Streamed text is assembled by choice and
eligible for capture after successful exhaustion. Use `with` or `async with`
around a stream when a loop might exit early. For older streams without cleanup
methods, the adapter closes the underlying response when it exposes `close()`
or `aclose()` and completes the span even when no cleanup method is available.
A stream abandoned without exhaustion or close has no completed span.

The [example](../../../../examples/01_basic_openai.py) makes a live call only
when run directly with `OPENAI_MODEL`, the optional OpenAI v1 client and your
own OpenAI environment configuration. It reports metadata from an in-memory
sink.
