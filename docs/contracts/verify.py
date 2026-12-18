"""Offline conformance checks for the versioned contract fixtures."""

import json
import math
import re
from datetime import datetime
from pathlib import Path


V1 = Path(__file__).with_name("v1")
MAX_BODY_BYTES = 1024 * 1024
MAX_TEXT_BYTES = 512 * 1024
MAX_DEPTH = 16
MAX_SAFE_NUMBER = 2**53 - 1
JSON_CONTENT_TYPE = re.compile(
    r'[ \t]*application/json[ \t]*(?:;[ \t]*charset[ \t]*=[ \t]*(?:utf-8|"utf-8")[ \t]*)?',
    re.ASCII | re.IGNORECASE,
)


class ContractError(ValueError):
    def __init__(self, status, code, pointer=None):
        super().__init__(code)
        self.status = status
        self.code = code
        self.pointer = pointer


def invalid(pointer=None):
    return ContractError(422, "invalid_batch", pointer)


def malformed():
    return ContractError(400, "malformed_json")


def too_large():
    return ContractError(413, "payload_too_large")


def check_depth(source):
    # Bound nesting before the JSON decoder allocates recursive containers.
    depth = 0
    in_string = False
    escaped = False
    for char in source:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > MAX_DEPTH:
                raise too_large()
        elif char in "]}":
            depth -= 1
            if depth < 0:
                raise malformed()


def unique_members(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise malformed()
        result[key] = value
    return result


def parse_int(token):
    if len(token.lstrip("-")) > 16:
        raise invalid()
    return int(token)


def reject_constant(_token):
    raise malformed()


def text_bytes(value):
    if isinstance(value, dict):
        return sum(text_bytes(key) + text_bytes(item) for key, item in value.items())
    if isinstance(value, list):
        return sum(text_bytes(item) for item in value)
    if isinstance(value, str):
        if "\x00" in value:
            raise invalid()
        try:
            return len(value.encode("utf-8"))
        except UnicodeEncodeError:
            raise invalid() from None
    if type(value) in (int, float) and not -MAX_SAFE_NUMBER <= value <= MAX_SAFE_NUMBER:
        raise invalid()
    return 0


def decode(raw):
    if len(raw) > MAX_BODY_BYTES:
        raise too_large()
    try:
        source = raw.decode("utf-8")
        check_depth(source)
        value = json.loads(
            source,
            object_pairs_hook=unique_members,
            parse_int=parse_int,
            parse_constant=reject_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise malformed() from None
    if text_bytes(value) > MAX_TEXT_BYTES:
        raise too_large()
    return value


SCHEMAS = {
    path.name: json.loads(path.read_text(encoding="utf-8"))
    for path in V1.glob("*.schema.json")
}
TYPES = {
    "null": (type(None),),
    "boolean": (bool,),
    "number": (int, float),
    "integer": (int,),
    "string": (str,),
    "array": (list,),
    "object": (dict,),
}


def matches(value, schema, document):
    """Evaluate the schema keywords used by these fixtures, with local refs only."""
    if isinstance(schema, bool):
        return schema
    if "$ref" in schema:
        target, _, fragment = schema["$ref"].partition("#")
        target = target or document
        node = SCHEMAS[target]
        for key in fragment.split("/")[1:]:
            node = node[key]
        if not matches(value, node, target):
            return False
    if "oneOf" in schema and sum(matches(value, branch, document) for branch in schema["oneOf"]) != 1:
        return False
    if "anyOf" in schema and not any(matches(value, branch, document) for branch in schema["anyOf"]):
        return False
    if "not" in schema and matches(value, schema["not"], document):
        return False
    if "type" in schema:
        allowed = schema["type"]
        if isinstance(allowed, str):
            allowed = [allowed]
        if not any(type(value) in TYPES[name] for name in allowed):
            return False
    if "const" in schema and (type(value), value) != (type(schema["const"]), schema["const"]):
        return False
    if "enum" in schema and value not in schema["enum"]:
        return False
    if type(value) in (int, float):
        return schema.get("minimum", -math.inf) <= value <= schema.get("maximum", math.inf)
    if isinstance(value, str):
        return (
            schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", math.inf)
            and re.search(schema.get("pattern", ""), value) is not None
        )
    if isinstance(value, list):
        return (
            schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", math.inf)
            and all(matches(item, schema.get("items", {}), document) for item in value)
        )
    if isinstance(value, dict):
        if not schema.get("minProperties", 0) <= len(value) <= schema.get("maxProperties", math.inf):
            return False
        if not all(key in value for key in schema.get("required", [])):
            return False
        properties = schema.get("properties", {})
        additional = schema.get("additionalProperties", {})
        for key, item in value.items():
            if not matches(key, schema.get("propertyNames", {}), document):
                return False
            rule = properties.get(key, additional)
            if not matches(item, rule, document):
                return False
    return True


def conforms(value, name):
    document = f"{name}.schema.json"
    return matches(value, SCHEMAS[document], document)


def validate_batch(raw):
    batch = decode(raw)
    if not isinstance(batch, dict) or type(batch.get("schema_version")) is not int:
        raise invalid("/schema_version")
    if batch["schema_version"] != 1:
        raise ContractError(422, "unsupported_schema_version", "/schema_version")
    if not conforms(batch, "batch"):
        raise invalid()
    for index, span in enumerate(batch["spans"]):
        path = f"/spans/{index}"
        if span["span_id"] == span["parent_span_id"]:
            raise invalid(f"{path}/parent_span_id")
        try:
            datetime.strptime(span["started_at"], "%Y-%m-%dT%H:%M:%S.%fZ")
        except ValueError:
            raise invalid(f"{path}/started_at") from None
        previous = 0
        for event_index, event in enumerate(span.get("events", [])):
            offset = event["offset_ns"]
            if not previous <= offset <= span["duration_ns"]:
                raise invalid(f"{path}/events/{event_index}/offset_ns")
            previous = offset
    return batch


def stable_content(value):
    if isinstance(value, dict):
        return {key: stable_content(item) for key, item in value.items()}
    if isinstance(value, list):
        return [stable_content(item) for item in value]
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def fingerprint(span):
    # Internal comparison encoding. It never leaves the reference model.
    return json.dumps(stable_content(span), sort_keys=True, ensure_ascii=False, separators=(",", ":"))


class FixtureIngest:
    """In-memory oracle for fixture outcomes, with the project supplied by the test."""

    def __init__(self):
        self.stored = {}

    def submit(self, raw, project, request_id, content_type="application/json", content_encoding=None):
        encoding = (content_encoding or "").strip(" \t").lower()
        if encoding not in {"", "identity"} or not JSON_CONTENT_TYPE.fullmatch(content_type or ""):
            return 415, {"code": "unsupported_media_type", "request_id": request_id}
        try:
            batch = validate_batch(raw)
            return 200, self.stage(batch, project)
        except ContractError as error:
            body = {"code": error.code, "request_id": request_id}
            if error.pointer is not None:
                body["pointer"] = error.pointer
            return error.status, body

    def stage(self, batch, project):
        new = {}
        duplicates = 0
        for index, span in enumerate(batch["spans"]):
            key = (project, span["span_id"])
            content = fingerprint(span)
            existing = new.get(key, self.stored.get(key))
            if existing is None:
                new[key] = content
            elif existing == content:
                duplicates += 1
            else:
                raise ContractError(409, "span_conflict", f"/spans/{index}")
        self.stored.update(new)
        return {"batch_id": batch["batch_id"], "accepted": len(new), "duplicates": duplicates}
