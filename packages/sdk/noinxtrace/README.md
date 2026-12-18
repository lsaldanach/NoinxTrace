# Instrumentation

**Planned module** · [Repository map](../../../docs/STRUCTURE.md)

Keep the public API small. The observation context owns parentage, the exporter owns network I/O and the schema owns wire compatibility.

## Planned contents

`__init__.py` for `init()`, `observe()`, `log_event()` and lifecycle calls, `context.py`, `exporter.py`, `wrappers/`.

## Capture policy

Use `noinxtrace.schemas.build_span` before enqueueing. Supply stable IDs,
timing and approved metadata labels. Pass only approved error identifiers for
`error_class` and `error_code`. The builder accepts event metadata as
`noinxtrace.schemas.SpanEvent` and rejects invalid metadata with a field-only
`ValueError`.

`noinxtrace.capture.CapturePolicy` defaults to metadata only. Use
`capture_input`, `capture_output`, `attribute_keys` and `event_attribute_keys`
to opt in independently. Each attribute allowlist selects exact top-level
keys. Nested values still pass through the same filters. Set `version` to
identify the applied policy snapshot.

The sanitizer inspects at most 1,024 nodes and keys per span. It accepts up to
eight nested capture containers and budgets 32 KiB of decoded UTF-8 text per
span, including metadata and keys. The exporter must enforce batch-wide wire
and decoded text limits separately. Oversized strings, unsupported objects,
cycles, invalid values and reserved keys are dropped. The sanitizer only
copies exact built-in types and drops common header and environment fields.

Key matching folds case and ignores underscores and hyphens. Values under
credential-like keys and strings matching obvious bearer, key, token or
private-key patterns are masked. A fully masked value gets a `masked`
envelope. Partial capture can include `[masked]` placeholders and gets a
`truncated` envelope if values hit limits or are dropped. An unusable top-level
value gets `omitted`. Attributes contain only the surviving fields. Free text
and arbitrary keys can still carry secrets that these patterns miss. Enable
capture only for content approved for telemetry.

Keep one `noinxtrace.capture.CaptureDiagnostics` per SDK instance and pass it
to `build_span`. On an unexpected sanitizer exception, the builder discards
all captured content in that span and increments `sanitizer_drops` once. The
counter carries only a number. Use it alongside delivery diagnostics.

## Review checkpoint

Do not import optional vendor clients at startup. Sanitize before enqueueing and bound both bytes and item count.
