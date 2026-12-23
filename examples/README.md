# Examples

[Repository map](../docs/STRUCTURE.md)

Show one request from capture through diagnosis using synthetic inputs. Every
example runs offline with local doubles. None needs a key, a server or a network.
Each prints a `Trace ID:` line and exits non-zero when its own checks fail.

## Run them

With the SDK installed in the Python environment, from the repository root:

```sh
uv run --directory packages/sdk python ../../examples/01_basic_openai.py
uv run --directory packages/sdk python ../../examples/02_async_agent_tools.py
uv run --directory packages/sdk python ../../examples/03_rag_pipeline.py
```

Without `uv`, use `PYTHONPATH=packages/sdk python3 -B examples/<name>.py`.

| Example | Shows | Expected output |
| --- | --- | --- |
| `01_basic_openai.py` | Three fake chat calls through `wrap_openai` and the real exporter on a fake transport. The transport answers 503 once, so the delivery shows one retry. One call has unknown token usage. | One `Trace ID:` line, three model lines with `input omitted`, `captured` and `masked`, then `Delivery: 4 acknowledged, 1 retries, 0 dropped`. |
| `02_async_agent_tools.py` | An async agent with nested tool spans, a cancelled `demo.prefetch` branch and a failing tool. | Three `Trace ID:` lines (success, failure, cancelled branch) and 16 spans. |
| `03_rag_pipeline.py` | Retrieval over synthetic documents and a fake model, scored against two cases. | `2/2 cases passed` and three `Trace ID:` lines with `captured`, `omitted` and `masked` input. |

`_fakes.py` holds the shared doubles: a fake transport and chat client, a guard
that turns any attempt to resolve a name, open a connection or send a datagram into an error, and
helpers that name capture states. The examples apply that guard to their
offline paths. Their `REVISION` object in `03_rag_pipeline.py` can also be
submitted as a [dataset revision](../docs/CONTRACTS.md#dataset-revisions).

## Capture states

Prompt and response text is off by default, so a span reports it as `omitted`.
Pass `CapturePolicy(capture_input=True, capture_output=True)` to a wrapped
client view to opt in per view. Text is then `captured`, and credential-looking
text becomes `masked` before export. Enable capture only for approved text.
By default the server keeps only the state, not the text.

## Real provider call

`01_basic_openai.py --live` makes one real call. It needs `OPENAI_MODEL`, the
optional OpenAI v1 package and your own `OPENAI_API_KEY` in the environment. It
refuses `OPENAI_BASE_URL` (or `OPENAI_API_BASE`) unless it is
`https://api.openai.com`, so the key cannot be sent to another address. It
spends provider credits, reads the key only through the OpenAI client and never
prints it. Nothing else in the repository makes a live call.

## Local stack

- `make seed` loads two synthetic projects with fixed data. See
  [seed two synthetic projects](../README.md#seed-two-synthetic-projects).
- `make demo`, or `02_async_agent_tools.py --local-stack`, sends one success
  and one failure trace to the `Local traces` project. Follow the
  [offline demo walkthrough](../README.md#run-the-offline-trace-demo).

## Measured setup time

The three examples ran in 0.8 to 1.2 seconds each, on Windows 11 with Python
3.14 and the SDK from this checkout, measured as wall-clock time of three runs
each. This excludes installing Python and the SDK. The
[Compose walkthrough](../docs/LOCAL-COMPOSE.md#verified-walkthrough) also verified
the demo and seed recipes. Clean setup and seed duration are still unmeasured.

The [smoke test](../packages/sdk/tests/test_examples.py) runs every example in a
subprocess with no provider variables, checks the trace ID and that no
credential-shaped text is printed, and proves that an example reaching for the
network fails.
