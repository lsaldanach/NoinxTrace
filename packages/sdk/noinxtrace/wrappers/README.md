# Provider adapters

**Planned module** · [Repository map](../../../../docs/STRUCTURE.md)

Map supported client calls to a common span. Make wrapping explicit and reversible.

## Planned contents

OpenAI, Anthropic and Ollama adapters, each with a supported-version table.

## Review checkpoint

Use synthetic envelopes. Preserve streaming order, early close and provider exceptions. Never copy authorization headers.
