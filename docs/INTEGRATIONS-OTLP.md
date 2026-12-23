# OpenTelemetry GenAI ingestion

Set `NOINXTRACE_OTLP_ENABLED=true` on the server to enable `POST /otlp/v1/traces`.
The route returns 404 by default. Apply the same [database revisions and runtime
settings](../apps/server/app/api/v1/README.md#span-ingestion) as SDK ingestion.

Configure the exporter with the full trace endpoint, for example
`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=https://api.example.test/otlp/v1/traces`.
Send `Authorization: Bearer <project ingest key>` using the exporter's trace
headers setting and load the key from the deployment's secret store. The key
selects the project. An ingest key can use both the SDK and OTLP routes for the
same project, and both routes share the same key and project quotas and
in-flight limit across all API instances. One project may hold at most a quarter
of that limit, rounded down and never below one.

The adapter accepts uncompressed OTLP/HTTP JSON (`application/json`, optionally
with `charset=utf-8`) and binary protobuf (`application/x-protobuf`). For
binary senders, provision the existing server `otlp` extra, for example with
`uv sync --locked --extra otlp` from `apps/server`. The JSON path works with the
base install. An enabled server without the extra returns 415 for protobuf.

## Mapping

The attribute allowlist is pinned to [OpenTelemetry Semantic Conventions
v1.37.0](https://github.com/open-telemetry/semantic-conventions/tree/v1.37.0/docs/gen-ai).

| Source | v1 field or behavior |
| --- | --- |
| OTLP span `name` | `name` |
| OTLP status code 0 (unset) or 1 (OK), including absent status | `status: success` |
| OTLP status code 2 (error) | `status: error`. Status message is discarded. |
| `gen_ai.operation.name` | `chat`, `text_completion`, `generate_content`, and `embeddings` produce `model`. `create_agent` and `invoke_agent` produce `agent`, `execute_tool` produces `tool`, and `retrieval` produces `retrieval`. Without an operation, a model label or usage produces `model`. Other spans use `custom`. |
| `gen_ai.provider.name` | `provider` |
| `gen_ai.response.model`, `gen_ai.request.model` | `model`. The response model takes precedence when both are present. |
| `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens` | `usage.input_tokens`, `usage.output_tokens`. Each absent count stays unknown. |
| `gen_ai.input.messages`, `gen_ai.system_instructions`, `gen_ai.output.messages` | The current [metadata-only storage policy](../apps/server/app/api/v1/README.md#span-ingestion) is applied for every project. Emit `input` or `output` with `state: masked` when the corresponding attribute is present. An absent attribute leaves its capture field absent. The adapter uses capture policy version 1 and discards message values before submitting the batch. |

JSON identifiers are case-insensitive hex strings. Protobuf identifiers are byte
fields. Trace IDs must contain 16 bytes, span IDs must contain 8 bytes, and each
present ID must be nonzero. A missing or empty parent ID represents a root.
The adapter validates identifiers on discarded span links as well. Convert IDs
to lowercase hex with any leading zeroes preserved. Define the namespace as
`uuid5(NAMESPACE_URL, "https://github.com/lsaldanach/NoinxTrace/otlp/v1")` and
derive the v1 trace UUID from `trace:<trace hex>`, and the span UUID from
`span:<trace hex>:<span hex>` in that namespace. For a parent UUID use the same
trace and the parent's span hex. The normal ingest transaction stores these
links and deduplicates by project and span UUID, including across encodings.

JSON timestamps can use decimal strings or integer tokens. The adapter truncates
the Unix nanosecond start timestamp to microseconds for `started_at` in UTC.
`duration_ns` is the exact integer difference between end and start.

All resource and instrumentation scope attributes, unlisted span attributes,
span events, links, trace state, flags, resource/scope metadata, and status
messages are discarded. The OTLP span kind does not set the v1 kind. OTLP export
from NoinxTrace, gRPC, compressed requests, and legacy GenAI attribute aliases
are unsupported. Senders should keep sensitive data out of span names and model
or provider labels, which are retained as metadata.

## Limits and responses

Each request must carry 1 to 100 spans. The [v1 ingestion limits](CONTRACTS.md#representation-and-validation)
apply, including 1 MiB while streaming the body, depth 16 including arrays, and
512 KiB of decoded text. The protobuf text budget counts the equivalent decoded
field names and string values. Rich structured message attributes can exceed
the raw nesting limit. Senders can omit captured messages entirely with the
current storage policy. Arrays and JSON-encoded content strings in recognized
message attributes are inspected before masking. The adapter also rejects
duplicate JSON members, repeated singular protobuf fields, and duplicate span
attribute keys. Reserved keys are checked before dropping any telemetry. The
check uses the v1 reserved key prefixes on dot-separated components, also
rejects `identity`-prefixed keys, `user.id`, and `enduser.id`, and applies inside
resources, scopes, events, links, and nested key/value lists.

A 200 acknowledges the committed request with an empty `ExportTraceServiceResponse`
in the same encoding (`{}` in JSON or zero bytes in protobuf). An identical
retry has the same outcome. Changes to discarded fields or masked values are
ignored by deduplication. A changed mapped span with the same ID rejects the
whole request with 409. There are no partial successes.

| HTTP status | Contract code | Condition |
| --- | --- | --- |
| 400 | `malformed_json` | Malformed wire body in either encoding. |
| 401 | `unauthenticated` | Missing, invalid or revoked project ingest key. |
| 403 | `forbidden` | Request rejected by the server authorization boundary. |
| 404 | — | Adapter disabled. |
| 409 | `span_conflict` | Different mapped content reused a span ID. |
| 413 | `payload_too_large` | Body, decoded text, or container depth exceeded its bound. |
| 415 | `unsupported_media_type` | Unsupported media type, encoding, or missing protobuf extra. |
| 422 | `invalid_batch` | Invalid shape, identifier or value, or a forbidden telemetry key. |
| 429 | `rate_limited` | Ingestion quota exhausted. |
| 503 | `temporarily_unavailable` | A slot, body deadline, or database failure prevented acknowledgement. |

Standard exporters retry 503 but not 500
([OTLP specification](https://opentelemetry.io/docs/specs/otlp/#retryable-response-codes)),
so a database failure that a later identical batch could pass answers 503. 500
is left for defects that the same batch would hit again, such as a constraint,
data or program limit error.

Errors use the [v1 error envelope](contracts/v1/error.schema.json) with a
server-generated request ID and, where available, a pointer into the mapped
v1 batch. Errors and server logs omit submitted payloads.

## Optional dependency provenance

The existing server lock pins `opentelemetry-proto` 1.46.2 (Apache-2.0), from
the OpenTelemetry Python project, and its `protobuf` runtime 7.37.1
(BSD-3-Clause), from the Protocol Buffers project. The lock names PyPI as the
registry and records SHA-256 digests for its distributions. License and origin
were checked against the installed metadata and license files. See the
[OpenTelemetry package source](https://github.com/open-telemetry/opentelemetry-python/tree/main/opentelemetry-proto)
and the [Protocol Buffers project](https://github.com/protocolbuffers/protobuf).
