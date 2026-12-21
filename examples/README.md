# Examples

[Repository map](../docs/STRUCTURE.md)

Show one request from capture through diagnosis using synthetic inputs.

## Examples

- `01_basic_openai.py` makes one explicitly configured OpenAI call.
- `02_async_agent_tools.py` produces one success trace and one failure trace with
  local fakes. Follow the [offline demo walkthrough](../README.md#run-the-offline-trace-demo).
- `03_rag_pipeline.py` evaluates two synthetic cases offline. See below.

## Offline synthetic RAG

Run `python examples/03_rag_pipeline.py` from the repository root with the
NoinxTrace SDK installed in that Python environment. The example evaluates two
synthetic cases, traces fake retrieval and generation to an in-memory sink,
and exits with a failure status if a case differs from its expected output.
It requires no credentials, server or provider. Its `REVISION` object can also
be submitted as a [dataset revision](../docs/CONTRACTS.md#dataset-revisions).

## Review checkpoint

Default to deterministic local doubles. Keep real provider access explicit, cost-aware and optional. Measure setup time before claiming a one-minute demo.
