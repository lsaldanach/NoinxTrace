# Python SDK

[Repository map](https://github.com/lsaldanach/NoinxTrace/blob/main/docs/STRUCTURE.md)

Capture spans from Python functions and model calls without waiting for a
server response. The SDK runs in your application process.

## Start tracing

With your Python environment active, run `python -m pip install ./packages/sdk`
from the checkout root. Follow [getting started](https://github.com/lsaldanach/NoinxTrace/blob/main/docs/GETTING-STARTED.md)
to create a project ingest key, instrument an agent and inspect its first trace.
Use the [offline examples](https://github.com/lsaldanach/NoinxTrace/blob/main/examples/README.md) to try instrumentation
without running the stack.

```python
from noinxtrace import init_from_env

init_from_env()
```

| Variable | Meaning |
| --- | --- |
| `NOINXTRACE_INGEST_KEY_FILE` | Path to a file that holds the project ingest key. |
| `NOINXTRACE_INGEST_KEY` | The key itself. Set this or the file variable, not both. |
| `NOINXTRACE_ENDPOINT` | Ingest URL. Defaults to `http://127.0.0.1:8000/v1/ingest`. |

With no key set, `init_from_env()` returns `False` and export stays off, so the
same code runs in tests and CI. Invalid settings raise `ValueError`. See
[export spans](https://github.com/lsaldanach/NoinxTrace/blob/main/packages/sdk/noinxtrace/README.md#export-spans) for the exact rules.

## Capture policy

The span builder defaults to metadata only. Opt in separately to input,
output, span attributes and event attributes. See the
[capture policy](https://github.com/lsaldanach/NoinxTrace/blob/main/packages/sdk/noinxtrace/README.md#capture-policy) for limits, masking and
diagnostics before enqueue.

## Framework callbacks

From the checkout root, install `"./packages/sdk[langchain]"` with pip for
LangChain Core and LangGraph, or `"./packages/sdk[litellm]"` for LiteLLM. Each
integration is imported explicitly.

**Python 3.10.** Both extras require Python 3.11 or later. On Python 3.10,
selecting either extra installs only the base SDK. See the
[dependency alerts](https://github.com/lsaldanach/NoinxTrace/blob/main/docs/RELEASE.md#dependency-alerts).

```python
from noinxtrace.integrations.langchain import LangChainCallback

handler = LangChainCallback()
result = runnable.invoke(value, config={"callbacks": [handler]})
```

Pass the same config to a compiled LangGraph or to `ainvoke`, `stream` or
`astream`. LangChain's callback IDs link graph nodes, chains, models and tools.
Use a fresh handler per top-level invocation and let the framework generate
unique run UUIDs. Reusing IDs can make late callbacks ambiguous.

```python
import litellm

from noinxtrace.integrations.litellm import LiteLLMCallback

tracker = LiteLLMCallback()
with tracker.track() as callbacks:
    result = litellm.completion(
        model="openai/gpt-4o-mini",
        messages=[{"role": "user", "content": "Hello"}],
        mock_response="Hello from the local fixture",
        **callbacks,
    )
```

Use a fresh `track()` block for each `completion` or `acompletion`. Consume a
stream inside its block. The per-call options are LiteLLM's
`success_callback` and `failure_callback` lists. If you already use them,
combine their entries with the generated lists. An active SDK `@observe()`
scope becomes the parent. LiteLLM can deliver a terminal callback in the
background. Task cancellation propagating through the block closes its span.
An abandoned stream can lack a terminal callback, so it may produce no span.

Spans use metadata-only capture by default and omit token counts the
framework did not report. Pass `policy=CapturePolicy(capture_input=True)` or
`policy=CapturePolicy(capture_output=True)` to opt in to approved content.
Import `CapturePolicy` from `noinxtrace.capture`. Chat input capture includes
text and supported roles. LangChain tool capture accepts structured inputs
and successful `ToolMessage` content. Plain tool results can contain handled
exceptions, so the callback omits them. Error callbacks record only the
exception class. Use stable operation names and model identifiers. Enable
chain capture only for approved state, since the [sanitizer](https://github.com/lsaldanach/NoinxTrace/blob/main/packages/sdk/noinxtrace/README.md#capture-policy)
recognizes specific keys and credential patterns in application data.

### Compatibility matrix

| Library | Python | Lowest tested (`compat/lowest/uv.lock`) | Latest tested (`uv.lock`) |
| --- | --- | --- | --- |
| LangChain Core | 3.11+ | `1.4.7` | `1.9.5` |
| LangGraph | 3.11+ | `1.2.14` | `1.3.5` |
| LiteLLM | 3.11+ | `1.108.3` | `1.114.2` |

The extras declare the lowest tested versions as their minimums. Both locked
environments run offline fixtures with LangChain fake models, compiled LangGraph
graphs and LiteLLM mock completions.

The SDK development group selects both extras through `integrations`. On
Python 3.10, that group installs the base SDK and the callback tests are skipped.
The separate [lowest environment](https://github.com/lsaldanach/NoinxTrace/blob/main/packages/sdk/compat/lowest/pyproject.toml) pins all three
frameworks and uses the local SDK. From `packages/sdk`, with both environments
already synced on Python 3.11 or later, run the checks offline:

```sh
uv run --offline --no-sync --group integrations python -m pytest tests/integrations tests/test_import_cost.py
uv run --offline --no-sync --project compat/lowest python -m pytest tests/integrations tests/test_import_cost.py
```

## Exporter

`noinxtrace.BatchExporter` is a sink that queues completed spans and sends them
in batches from one background daemon thread. The base SDK has no required
runtime dependencies: the default `HttpTransport` uses only the standard library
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
[instrumentation guide](https://github.com/lsaldanach/NoinxTrace/blob/main/packages/sdk/noinxtrace/README.md#export-spans) for exporter limits
and retry behavior.

## Diagnostics

`noinxtrace.diagnostics()` reads an immutable `ExporterDiagnostics` snapshot
without draining the queue. `flush(timeout)` and `shutdown(timeout)` return
that same type, including with the default sink. Sinks without an SDK exporter report zero delivery counters.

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
starts a new trace. New processes need a separate handoff. A disabled or failing
exporter leaves application results, exceptions and cancellation unchanged. Generator and async
generator decoration raises `TypeError` immediately. See the
[instrumentation guide](https://github.com/lsaldanach/NoinxTrace/blob/main/packages/sdk/noinxtrace/README.md) for the sink API and examples.

## Bootstrap

The base `noinxtrace` package has no required runtime dependencies. The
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
uv run --project "/path/to/checkout/packages/sdk" --no-sync python -I -c "from importlib.metadata import requires; import noinxtrace; assert all('; extra ==' in requirement for requirement in requires('noinxtrace') or ()); print(noinxtrace.__file__)"
```

This sync uses the SDK's project environment and removes its development tools.
Run the development sync again to restore them.

## Releases

No release exists yet. See [release and support](https://github.com/lsaldanach/NoinxTrace/blob/main/docs/RELEASE.md).
