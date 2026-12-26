# Provider adapters

[Repository map](../../../../docs/STRUCTURE.md)

## OpenAI

| Client | Instrumented surface |
| --- | --- |
| `openai>=1,<4` | `OpenAI.chat.completions.create` and `AsyncOpenAI.chat.completions.create`, including `stream=True` with sync or async iteration, context managers and explicit `close()` or `aclose()` |

The adapter uses duck typing and the SDK has no OpenAI dependency. It is
checked against [real client releases](#tested-client-versions) over a local
HTTP server. Instrumentation covers Chat Completions `create` only. The
Responses API (`client.responses.create`) is not instrumented. Neither are
`chat.completions.parse`, `chat.completions.stream`, raw-response helpers or
clients returned by `with_options()`. Those calls work as usual and record no
model span. Wrap each configured client view you want instrumented.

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
`stream_options={"include_usage": True}` where the provider supports it. The
`openai` 1.0.0 client has no `stream_options` argument.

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
when run directly with `OPENAI_MODEL`, the optional OpenAI client and your
own OpenAI environment configuration. It reports metadata from an in-memory
sink.

## Anthropic and Ollama

| Client | Instrumented calls | Stream fields collected | Unsupported stream fields |
| --- | --- | --- | --- |
| `anthropic>=0.26,<3`: `Anthropic` and `AsyncAnthropic` | `messages.create(...)`, `messages.create(..., stream=True)`, and `with` or `async with messages.stream(...)` | Model and usage from `message_start`, cumulative usage updates from `message_delta`, text blocks and text deltas, client `tool_use` block names and count | Tool IDs and incremental JSON arguments, server tool calls and results, thinking, signatures, citations, stop reasons, cache usage breakdowns and unknown events |
| `ollama>=0.4,<0.7`: `Client` and `AsyncClient` | `chat(...)` and `chat(..., stream=True)` yielding dicts or response objects | Model, `message.content` text, `message.tool_calls` names and count, and reported `prompt_eval_count` and `eval_count` | Tool arguments and IDs, thinking, images, timing and load metrics, completion reasons and unknown fields |

Both adapters use duck typing. Additional endpoints, raw response helpers and
client views created by the provider are outside the instrumented surface.

```python
from noinxtrace.wrappers.anthropic import wrap_anthropic
from noinxtrace.wrappers.ollama import wrap_ollama

anthropic = wrap_anthropic(configured_anthropic_client)
ollama = wrap_ollama(configured_ollama_client)
```

The wrappers preserve request arguments, response objects and yielded
event or chunk objects. Wrapping the same instrumented view keeps its
original policy. Both report `input_tokens` and `output_tokens` from valid
provider counts. Missing and invalid counts stay absent. Anthropic reports
the latest valid cumulative count for each field. Its cache counters stay
separate from the reported `input_tokens` value. Ollama typically reports
usage in its final chunk.

To capture response tool metadata, allowlist `tool_call_count`, `tool_names`,
or both in `CapturePolicy(attribute_keys=(...))`. The selected fields appear
under `attributes` when available. Names are unique, ordered by first
appearance and filtered by a label pattern and the credential sanitizer.
Counts cover up to 64 observed calls. Anthropic associates calls with the
first 64 content block indices. Ollama combines repeated stream entries with
the same `function.index` and counts unindexed entries as separate occurrences.
Tool arguments stay outside capture under every policy.

Use `CapturePolicy(capture_input=True, capture_output=True)` to opt in to
message text. Capture supports reusable message lists and tuples, plain text
and typed text parts. Multipart or streamed text is checked for credential
patterns after assembly. Request options, top-level Anthropic `system` blocks,
binary content, client configuration and headers stay outside capture.

Full consumption finishes the span successfully. Closing a partial stream
or cancelling the task finishes it once as `cancelled`. Partial spans can
include usage and tool metadata already reported. Output text requires
successful completion. Provider exceptions propagate unchanged and telemetry
records only the exception class. A stream left open without consumption or
cleanup has no completed span.

For Anthropic `messages.stream(...)`, iterate events or use `text_stream`,
`get_final_message()`, `get_final_text()` or `until_done()`. When a helper
drains the underlying stream, telemetry uses the final message or the client's
final message snapshot, if exposed. Exit the context to close an unfinished
Anthropic stream. For Ollama generators, call `close()` or `await aclose()`
when stopping before exhaustion.

## Tested client versions

The tests in [`tests/real_clients`](../../tests/real_clients) run each adapter
with the provider's own package against a loopback server that answers in the
provider's wire format. No request reaches a provider.

| Package | Range | Releases tested |
| --- | --- | --- |
| `openai` | `>=1,<4` | 1.0.0, 1.109.1, 2.54.0, 3.74.1, 3.76.1 |
| `anthropic` | `>=0.26,<3` | 0.26.0, 0.27.0, 0.40.0, 1.17.0, 2.25.0 |
| `ollama` | `>=0.4,<0.7` | 0.4.0, 0.6.5 |

The SDK test suite runs the releases in `uv.lock`. The other releases were run
by hand with the same tests, so repeat that run before widening a range. Lower
releases are outside the ranges for faults in the client itself: `anthropic`
0.16 to 0.25 fail inside `messages.stream` with current Pydantic, and
`ollama` 0.3 raises `RuntimeError` instead of `ResponseError` when an async
stream is refused. Old `openai` and `anthropic` releases, including both lowest
ones, also need `httpx<0.28`.
