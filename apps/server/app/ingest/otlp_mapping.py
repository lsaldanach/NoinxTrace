"""Decode OTLP and project a small GenAI allowlist onto the v1 span contract."""

import json
import re
from base64 import b64decode
from datetime import datetime, timedelta, timezone
from uuid import NAMESPACE_URL, uuid4, uuid5

from app.ingest.decode import (
    MAX_DEPTH,
    MAX_SAFE_NUMBER,
    MAX_TEXT_BYTES,
    _check_depth,
    _check_values,
    _malformed,
    _reject_constant,
    _unique_members,
    decode,
)
from app.ingest.errors import IngestError, invalid_batch, payload_too_large
from app.ingest.validation import _RESERVED_PREFIXES, _label

GENAI_SEMCONV_VERSION = "1.37.0"
_NAMESPACE = uuid5(NAMESPACE_URL, "https://github.com/lsaldanach/NoinxTrace/otlp/v1")
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)  # noqa: UP017 - Python 3.10
_MAX_UINT64 = 2**64 - 1
_HEX_ID = re.compile(r"[0-9a-fA-F]+")
_DECIMAL = re.compile(r"-?(?:0|[1-9][0-9]{0,19})")
_TIMESTAMPS = {"startTimeUnixNano", "endTimeUnixNano", "timeUnixNano"}
_MODEL_OPERATIONS = {"chat", "text_completion", "generate_content", "embeddings"}
_OTHER_OPERATIONS = {
    "create_agent": "agent",
    "invoke_agent": "agent",
    "execute_tool": "tool",
    "retrieval": "retrieval",
}
_TEXT_ATTRIBUTES = {
    "gen_ai.provider.name": 64,
    "gen_ai.operation.name": 128,
    "gen_ai.request.model": 128,
    "gen_ai.response.model": 128,
}
_USAGE_ATTRIBUTES = {
    "gen_ai.usage.input_tokens": "input_tokens",
    "gen_ai.usage.output_tokens": "output_tokens",
}
_CONTENT_ATTRIBUTES = {
    "gen_ai.input.messages": "input",
    "gen_ai.system_instructions": "input",
    "gen_ai.output.messages": "output",
}
_RESERVED = (*_RESERVED_PREFIXES, "identity")


def _parse_int(token: str) -> int:
    if len(token.lstrip("-")) > 20:
        raise invalid_batch()
    return int(token)


def decode_json(raw: bytes | bytearray):
    # OTLP permits both numeric tokens and decimal strings for uint64 timestamps.
    # Keep native ingestion's UTF-8, duplicate-member and pre-decode nesting checks.
    try:
        source = raw.decode("utf-8")
        _check_depth(source)
        return json.loads(
            source,
            object_pairs_hook=_unique_members,
            parse_int=_parse_int,
            parse_constant=_reject_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise _malformed() from None


def _wire_varint(raw: memoryview, cursor: int) -> tuple[int, int]:
    value = 0
    for shift in range(0, 70, 7):
        if cursor >= len(raw):
            break
        byte = raw[cursor]
        cursor += 1
        value |= (byte & 127) << shift
        if byte < 128 and value <= _MAX_UINT64:
            return value, cursor
    raise _malformed()


def _check_wire_depth(raw: memoryview, descriptor, depth: int = 1) -> None:
    """Bound known submessages before protobuf's recursive decoder runs."""
    if depth > MAX_DEPTH:
        raise payload_too_large()
    cursor = 0
    seen = set()
    while cursor < len(raw):
        tag, cursor = _wire_varint(raw, cursor)
        number, wire_type = divmod(tag, 8)
        field = descriptor.fields_by_number.get(number)
        if field is not None and not field.is_repeated:
            identity = field.containing_oneof or number
            if identity in seen:
                # Prevent scalar and oneof overwrites from hiding telemetry.
                raise _malformed()
            seen.add(identity)
        if wire_type == 2:
            size, cursor = _wire_varint(raw, cursor)
            end = cursor + size
            if end > len(raw):
                raise _malformed()
            if field is not None and field.message_type is not None:
                _check_wire_depth(
                    raw[cursor:end], field.message_type, depth + 1 + field.is_repeated
                )
            cursor = end
        elif wire_type == 0:
            _, cursor = _wire_varint(raw, cursor)
        elif wire_type in (1, 5):
            cursor += 8 if wire_type == 1 else 4
            if cursor > len(raw):
                raise _malformed()
        else:
            # OTLP has no deprecated group fields.
            raise _malformed()


def decode_protobuf(raw: bytes | bytearray) -> dict:
    try:
        from google.protobuf.json_format import MessageToDict
        from google.protobuf.message import DecodeError
        from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
            ExportTraceServiceRequest,
        )
    except ImportError:
        raise IngestError(415, "unsupported_media_type") from None

    request = ExportTraceServiceRequest()
    _check_wire_depth(memoryview(raw), request.DESCRIPTOR)
    try:
        request.ParseFromString(bytes(raw))
    except DecodeError:
        raise _malformed() from None
    return MessageToDict(request, use_integers_for_enums=True)


def _reserved(key: str) -> bool:
    for part in key.casefold().replace("_", "").replace("-", "").split("."):
        if part in {"isadmin", "userid", "enduserid"} or part.startswith(_RESERVED):
            return True
    return key.casefold() in {"user.id", "enduser.id"}


def _integer(value, low: int, high: int) -> int:
    if isinstance(value, str) and _DECIMAL.fullmatch(value):
        value = int(value)
    if type(value) is not int or not low <= value <= high:
        raise invalid_batch()
    return value


def _check_telemetry(value, remaining: int) -> int:
    # Inspect before dropping anything, including resource, scope, link and event
    # attributes and nested OTLP KeyValueList entries.
    if isinstance(value, dict):
        attr_key = value.get("key")
        if isinstance(attr_key, str) and _reserved(attr_key):
            raise invalid_batch()
        for key, item in value.items():
            if _reserved(key):
                raise invalid_batch()
            remaining = _check_values(key, remaining)
            if key in _TIMESTAMPS:
                _integer(item, 0, _MAX_UINT64)
                if type(item) is int:
                    continue
            if key == "intValue":
                _integer(item, -MAX_SAFE_NUMBER, MAX_SAFE_NUMBER)
            if key == "doubleValue" and type(item) not in (int, float):
                raise invalid_batch()
            remaining = _check_telemetry(item, remaining)
    elif isinstance(value, list):
        for item in value:
            remaining = _check_telemetry(item, remaining)
    else:
        remaining = _check_values(value, remaining)
    return remaining


def _record(value) -> dict:
    if not isinstance(value, dict):
        raise invalid_batch()
    return value


def _records(record: dict, key: str) -> list[dict]:
    values = record.get(key, [])
    if not isinstance(values, list):
        raise invalid_batch()
    return [_record(item) for item in values]


def _identifier(value, size: int, protobuf: bool, *, root_allowed: bool = False):
    if not isinstance(value, str):
        raise invalid_batch()
    if root_allowed and value == "":
        return None
    if protobuf:
        raw = b64decode(value)  # Canonical bytes from MessageToDict, never JSON input.
    else:
        if len(value) != size * 2 or _HEX_ID.fullmatch(value) is None:
            raise invalid_batch()
        raw = bytes.fromhex(value)
    if len(raw) != size or not any(raw):
        raise invalid_batch()
    return raw.hex()


def _attributes(span: dict) -> dict:
    retained = {}
    seen = set()
    for attr in _records(span, "attributes"):
        key = attr.get("key")
        if not isinstance(key, str) or not key or key in seen:
            raise invalid_batch()
        seen.add(key)
        if key in _TEXT_ATTRIBUTES or key in _USAGE_ATTRIBUTES:
            value_field = "stringValue" if key in _TEXT_ATTRIBUTES else "intValue"
            value = _record(attr.get("value"))
            if value.keys() != {value_field}:
                raise invalid_batch()
            value = value[value_field]
            if key in _TEXT_ATTRIBUTES:
                if not _label(value, _TEXT_ATTRIBUTES[key]):
                    raise invalid_batch()
            else:
                value = _integer(value, 0, 2_147_483_647)
            retained[key] = value
        elif key in _CONTENT_ATTRIBUTES:
            value = _record(attr.get("value"))
            # Some SDKs serialize structured GenAI messages as a JSON string.
            # Inspect that representation too before replacing it with a marker.
            content = value.get("stringValue")
            if value.keys() == {"stringValue"} and isinstance(content, str):
                if content.lstrip().startswith(("[", "{")):
                    _check_telemetry(decode(content.encode("utf-8")), MAX_TEXT_BYTES)
            elif value.keys() != {"arrayValue"} or not isinstance(
                value["arrayValue"], dict
            ):
                raise invalid_batch()
            retained[key] = True
    return retained


def _map_span(span: dict, protobuf: bool) -> dict:
    trace = _identifier(span.get("traceId"), 16, protobuf)
    ident = _identifier(span.get("spanId"), 8, protobuf)
    parent = _identifier(span.get("parentSpanId", ""), 8, protobuf, root_allowed=True)
    for link in _records(span, "links"):
        _identifier(link.get("traceId"), 16, protobuf)
        _identifier(link.get("spanId"), 8, protobuf)

    start = _integer(span.get("startTimeUnixNano"), 0, _MAX_UINT64)
    end = _integer(span.get("endTimeUnixNano"), start, _MAX_UINT64)
    started = _EPOCH + timedelta(microseconds=start // 1000)
    status = _record(span.get("status", {})).get("code", 0)
    if type(status) is not int or status not in (0, 1, 2):
        raise invalid_batch()

    attrs = _attributes(span)
    operation = attrs.get("gen_ai.operation.name")
    provider = attrs.get("gen_ai.provider.name")
    model = attrs.get("gen_ai.response.model", attrs.get("gen_ai.request.model"))
    usage = {
        field: attrs[key] for key, field in _USAGE_ATTRIBUTES.items() if key in attrs
    }
    kind = _OTHER_OPERATIONS.get(operation, "custom")
    if operation in _MODEL_OPERATIONS or (operation is None and (model or usage)):
        kind = "model"
    result = {
        "trace_id": str(uuid5(_NAMESPACE, f"trace:{trace}")),
        "span_id": str(uuid5(_NAMESPACE, f"span:{trace}:{ident}")),
        "parent_span_id": str(uuid5(_NAMESPACE, f"span:{trace}:{parent}"))
        if parent is not None
        else None,
        "name": span.get("name"),
        "kind": kind,
        "status": "error" if status == 2 else "success",
        "started_at": started.isoformat(timespec="microseconds").replace("+00:00", "Z"),
        "duration_ns": end - start,
        "capture_policy_version": 1,
    }
    if provider is not None:
        result["provider"] = provider
    if model is not None:
        result["model"] = model
    if usage:
        result["usage"] = usage
    for key, field in _CONTENT_ATTRIBUTES.items():
        if key in attrs:
            # The current server policy for every project is metadata-only.
            result[field] = {"state": "masked"}
    return result


def map_batch(data, *, protobuf: bool = False) -> dict:
    _check_telemetry(data, MAX_TEXT_BYTES)
    spans = []
    for resource in _records(_record(data), "resourceSpans"):
        for scope in _records(resource, "scopeSpans"):
            for span in _records(scope, "spans"):
                if len(spans) == 100:
                    raise invalid_batch()
                spans.append(_map_span(span, protobuf))
    return {"schema_version": 1, "batch_id": str(uuid4()), "spans": spans}
