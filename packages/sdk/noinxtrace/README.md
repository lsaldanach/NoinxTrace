# Instrumentation

**Planned module** · [Repository map](../../../docs/STRUCTURE.md)

Keep the public API small. The observation context owns parentage, the exporter owns network I/O and the schema owns wire compatibility.

## Planned contents

`__init__.py` for `init()`, `observe()`, `log_event()` and lifecycle calls, `context.py`, `schemas.py`, `exporter.py`, `wrappers/`.

## Review checkpoint

Do not import optional vendor clients at startup. Sanitize before enqueueing and bound both bytes and item count.
