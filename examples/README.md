# Examples

[Repository map](../docs/STRUCTURE.md)

Follow a request from capture through diagnosis using synthetic inputs. By
default, each example runs offline with local doubles and prints a `Trace ID:`
line. It exits non-zero when its own checks fail.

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
optional OpenAI package and your own `OPENAI_API_KEY` in the environment. It
refuses `OPENAI_BASE_URL` (or `OPENAI_API_BASE`) unless it is
`https://api.openai.com`, so the key cannot be sent to another address. It
spends provider credits, reads the key only through the OpenAI client and never
prints it.

## Local stack

Start the stack and [create the administrator](../docs/GETTING-STARTED.md#1-start-the-stack).

### Run the offline trace demo

From the root, run `make demo` or its equivalent.

```sh
PYTHONPATH=packages/sdk python3 -B examples/02_async_agent_tools.py --local-stack
```

Enter the local administrator username and hidden password. The demo signs in
on loopback, creates a five-minute ingest key for `Local traces` and requests
revocation of the key and session on exit. Each successful run adds two traces
with ten acknowledged spans, using a fake model and synthetic tools.

In the [dashboard](http://127.0.0.1:3000/traces), choose `Local traces` and open
the two newest demo traces. Each starts at `demo.agent` and includes
`demo.lookup` with child `demo.read_record`, a fake model span and
`demo.validate`. The failure trace marks `demo.validate` and `demo.agent` as
errors and shows `DemoToolError`. The SDK masks a synthetic token in the model
span's input and output before sending. The default project policy stores the
capture states without the text.

### Run a regression

[`evaluation/`](evaluation/) holds three synthetic cases (`cases.json`) and the
answers to score (`run.json`), checked with exact match, JSON validity and a
regular expression. Follow
[Run a regression evaluation](../docs/GETTING-STARTED.md#run-a-regression-evaluation).

### Seed two synthetic projects

```sh
make seed
```

With the stack running, enter the administrator username and hidden password.
The seed adds fixed data to `Seed: support desk` and `Seed: research lab`. Both
projects reuse the same trace and span IDs so you can check project isolation.
They include nested traces, errors, a cancelled branch, unknown token usage and
all three capture states. A second run adds nothing to an intact seed.

The command runs inside the Compose network. It writes only after confirming
an admin membership, accepts a loopback API or the Compose API service from the
migration container, and requires a local database without connection options.
Each project gets a short-lived key held only in memory and revoked on exit.
The seed prints neither keys nor passwords. Rebuild with `make up` after
updating because the seed command ships in the server image.

The [verified Compose walkthrough](../docs/LOCAL-COMPOSE.md#verified-walkthrough)
covers the demo, seed, sign-in, project selection and trace inspection on WSL 2.

## Measured setup time

The three examples ran in 0.8 to 1.2 seconds each, on Windows 11 with Python
3.14 and the SDK from this checkout, measured as wall-clock time of three runs
each. This excludes installing Python and the SDK. The
[Compose walkthrough](../docs/LOCAL-COMPOSE.md#verified-walkthrough) also verified
the demo and seed recipes.

The [smoke test](../packages/sdk/tests/test_examples.py) runs every example in a
subprocess with no provider variables, checks the trace ID and that no
credential-shaped text is printed, and proves that an example reaching for the
network fails.
