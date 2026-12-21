"""Strict settings for the versioned, in-process evaluator contract."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from ._result import EvaluationError


class _SettingsV1(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    version: Annotated[int, Field(ge=1, le=1)]


class ExactMatch(_SettingsV1):
    kind: Literal["exact_match"]
    normalization: Literal["none", "nfc"] = "none"


class JsonValidity(_SettingsV1):
    kind: Literal["json_validity"]


class BoundedRegex(_SettingsV1):
    kind: Literal["bounded_regex"]
    pattern: str = Field(repr=False)


_V1 = TypeAdapter(
    Annotated[ExactMatch | JsonValidity | BoundedRegex, Field(discriminator="kind")]
)


def parse_settings(raw: object) -> ExactMatch | JsonValidity | BoundedRegex:
    # Bound the flat envelope before Pydantic sees it. Accept plain data only.
    if (
        type(raw) is not dict
        or len(raw) > 3
        or any(type(key) is not str or len(key) > 13 for key in raw)
    ):
        raise EvaluationError("invalid_settings")
    version = raw.get("version")
    if type(version) is not int:
        raise EvaluationError("invalid_settings")
    if version != 1:
        raise EvaluationError("unsupported_version")
    if type(raw.get("kind")) is not str or len(raw["kind"]) > 16:
        raise EvaluationError("invalid_settings")
    if "normalization" in raw and (
        type(raw["normalization"]) is not str or len(raw["normalization"]) > 4
    ):
        raise EvaluationError("invalid_settings")
    if "pattern" in raw and type(raw["pattern"]) is not str:
        raise EvaluationError("invalid_settings")
    try:
        return _V1.validate_python(raw)
    except ValidationError:
        raise EvaluationError("invalid_settings") from None
