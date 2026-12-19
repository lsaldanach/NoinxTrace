"""Enforce the v1 transport limits before validating protocol records."""

import json
import re

from app.ingest.errors import IngestError, invalid_batch, payload_too_large

MAX_BODY_BYTES = 1_048_576
MAX_TEXT_BYTES = 524_288
MAX_DEPTH = 16
MAX_SAFE_NUMBER = 2**53 - 1

_JSON_TYPE = re.compile(
    r'[ \t]*application/json[ \t]*(?:;[ \t]*charset[ \t]*=[ \t]*(?:utf-8|"utf-8")[ \t]*)?',
    re.ASCII | re.IGNORECASE,
)


def check_representation(content_types: list[str], encodings: list[str]) -> None:
    if (
        len(content_types) != 1
        or not _JSON_TYPE.fullmatch(content_types[0])
        or len(encodings) > 1
        or any(
            value.strip(" \t").lower() not in {"", "identity"} for value in encodings
        )
    ):
        raise IngestError(415, "unsupported_media_type")


def _malformed() -> IngestError:
    return IngestError(400, "malformed_json")


def _check_depth(source: str) -> None:
    closing = []
    in_string = escaped = False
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
            if len(closing) == MAX_DEPTH:
                raise payload_too_large()
            closing.append("]" if char == "[" else "}")
        elif char in "]}" and (not closing or closing.pop() != char):
            raise _malformed()


def _unique_members(pairs):
    members = {}
    for key, value in pairs:
        if key in members:
            raise _malformed()
        members[key] = value
    return members


def _parse_int(token: str) -> int:
    # Avoid integer conversion work proportional to an untrusted token length.
    if len(token.lstrip("-")) > 16:
        raise invalid_batch()
    return int(token)


def _reject_constant(_token: str) -> None:
    raise _malformed()


def _check_values(value, remaining: int) -> int:
    if isinstance(value, dict):
        for key, item in value.items():
            remaining = _check_values(key, remaining)
            remaining = _check_values(item, remaining)
    elif isinstance(value, list):
        for item in value:
            remaining = _check_values(item, remaining)
    elif isinstance(value, str):
        if "\x00" in value:
            raise invalid_batch()
        try:
            remaining -= len(value.encode("utf-8"))
        except UnicodeEncodeError:
            raise invalid_batch() from None
        if remaining < 0:
            raise payload_too_large()
    elif (
        type(value) in (int, float) and not -MAX_SAFE_NUMBER <= value <= MAX_SAFE_NUMBER
    ):
        raise invalid_batch()
    return remaining


def decode(raw: bytes | bytearray):
    if len(raw) > MAX_BODY_BYTES:
        raise payload_too_large()
    try:
        source = raw.decode("utf-8")
        _check_depth(source)
        value = json.loads(
            source,
            object_pairs_hook=_unique_members,
            parse_int=_parse_int,
            parse_constant=_reject_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise _malformed() from None
    _check_values(value, MAX_TEXT_BYTES)
    return value
