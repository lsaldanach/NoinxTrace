# Examples

[Repository map](../docs/STRUCTURE.md)

Show one request from capture through diagnosis using synthetic inputs.

## Examples

- `01_basic_openai.py` makes one explicitly configured OpenAI call.
- `02_async_agent_tools.py` produces one success trace and one failure trace with
  local fakes. Follow the [offline demo walkthrough](../README.md#run-the-offline-trace-demo).
- `03_rag_pipeline.py` is planned.

## Review checkpoint

Default to deterministic local doubles. Keep real provider access explicit, cost-aware and optional. Measure setup time before claiming a one-minute demo.
