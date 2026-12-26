"""Validate the bounded regression run request."""

import json
import re
from typing import Annotated
from uuid import UUID

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from app.dataset_validation import MAX_BODY_BYTES, MAX_CASES, value_size
from app.evaluation.compare import MAX_EVALUATORS
from app.ingest.search_text import _sensitive_key, has_credential_shape

IDEMPOTENCY_KEY = re.compile(r"[A-Za-z0-9._~-]{8,128}")


def _canonical_uuid(value: object) -> UUID:
    if isinstance(value, str):
        parsed = UUID(value)
        if value == str(parsed):
            return parsed
    raise ValueError("invalid identifier")


Identifier = Annotated[UUID, BeforeValidator(_canonical_uuid)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


def _check_text(text: str) -> None:
    if has_credential_shape(text):
        raise ValueError("credential shape")


def check_content(value: object) -> None:
    """Reject credential shapes and sensitive keys anywhere in a JSON value."""
    if isinstance(value, str):
        _check_text(value)
    elif isinstance(value, dict):
        for key, child in value.items():
            # A flag or an empty field is never a credential, whatever its name.
            flag = child is None or isinstance(child, bool)
            if not isinstance(key, str) or (not flag and _sensitive_key(key)):
                raise ValueError("invalid or sensitive JSON key")
            _check_text(key)
            check_content(child)
    elif isinstance(value, list):
        for child in value:
            check_content(child)


class CandidateOutput(_Strict):
    position: Annotated[int, Field(ge=1, le=MAX_CASES)]
    output: object = Field(repr=False)

    @field_validator("output")
    @classmethod
    def _bounded(cls, value: object) -> object:
        value_size(value)
        check_content(value)
        return value


class Candidate(_Strict):
    label: Annotated[str, Field(min_length=1, max_length=64)]
    outputs: Annotated[list[CandidateOutput], Field(max_length=MAX_CASES)]

    @field_validator("label")
    @classmethod
    def _label(cls, value: str) -> str:
        if not value.strip() or not value.isprintable():
            raise ValueError("invalid label")
        _check_text(value)
        return value

    @model_validator(mode="after")
    def _bounded_outputs(self) -> "Candidate":
        positions = [item.position for item in self.outputs]
        if len(set(positions)) != len(positions):
            raise ValueError("duplicate position")
        size = sum(
            len(json.dumps(item.output, ensure_ascii=False).encode("utf-8"))
            for item in self.outputs
        )
        if size > MAX_BODY_BYTES:
            raise ValueError("outputs too large")
        return self


class Thresholds(_Strict):
    min_pass_bp: Annotated[int, Field(ge=0, le=10_000)] = 10_000
    max_regressions: Annotated[int, Field(ge=0, le=MAX_CASES)] = 0


class RunRequest(_Strict):
    dataset_id: Identifier
    revision_id: Identifier
    candidate: Candidate
    baseline_run_id: Identifier | None = None
    evaluators: Annotated[
        list[dict[str, object]], Field(min_length=1, max_length=MAX_EVALUATORS)
    ]
    thresholds: Thresholds = Thresholds()

    @field_validator("evaluators")
    @classmethod
    def _patterns(cls, value: list[dict[str, object]]) -> list[dict[str, object]]:
        for settings in value:
            if isinstance(pattern := settings.get("pattern"), str):
                _check_text(pattern)
        return value
