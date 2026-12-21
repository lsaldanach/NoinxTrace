"""Validate the bounded dataset write contract."""

import json
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

MAX_CASES = 50
MAX_BODY_BYTES = 256 * 1024
MAX_VALUE_BYTES = 64 * 1024
MAX_DEPTH = 8


def _check_depth(value: object, depth: int = 0) -> None:
    if not isinstance(value, (dict, list)):
        return
    if depth == MAX_DEPTH:
        raise ValueError("JSON value too deep")
    for child in value.values() if isinstance(value, dict) else value:
        _check_depth(child, depth + 1)


def value_size(value: object) -> int:
    _check_depth(value)
    size = len(
        json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )
    if size > MAX_VALUE_BYTES:
        raise ValueError("JSON value too large")
    return size


class DatasetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    name: Annotated[str, Field(min_length=1, max_length=128)]

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        if not value.strip() or not value.isprintable():
            raise ValueError("invalid dataset name")
        return value


class SyntheticCase(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    provenance: Literal["synthetic"]
    input: object
    expected_output: object

    @field_validator("input", "expected_output")
    @classmethod
    def _validate_value(cls, value: object) -> object:
        value_size(value)
        return value


class CaptureCase(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    provenance: Literal["capture"]
    source_trace_id: UUID
    source_span_id: UUID

    @field_validator("source_trace_id", "source_span_id", mode="before")
    @classmethod
    def _parse_uuid(cls, value: object) -> UUID:
        if isinstance(value, str):
            parsed = UUID(value)
            if value == str(parsed):
                return parsed
        raise ValueError("invalid source ID")


Case = Annotated[SyntheticCase | CaptureCase, Field(discriminator="provenance")]


class RevisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    version: Annotated[int, Field(ge=1, le=2**31 - 1)]
    cases: Annotated[list[Case], Field(min_length=1, max_length=MAX_CASES)]
