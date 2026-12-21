"""Offline deterministic evaluators for authorized dataset case values."""

from app.dataset_validation import MAX_VALUE_BYTES
from app.ingest.decode import decode
from app.ingest.errors import IngestError

from ._exact import exact_match
from ._regex import regex_match
from ._result import ErrorCode, EvaluationError, EvaluationResult
from ._settings import BoundedRegex, ExactMatch, parse_settings

__all__ = ["ErrorCode", "EvaluationResult", "evaluate"]

_MISSING = object()


def _json_validity(candidate: object) -> EvaluationResult:
    if type(candidate) is not str:
        raise EvaluationError("invalid_input")
    if len(candidate) > MAX_VALUE_BYTES:
        raise EvaluationError("input_limit_exceeded")
    try:
        raw = candidate.encode("utf-8")
    except UnicodeEncodeError:
        return EvaluationResult("fail", "invalid_json")
    if len(raw) > MAX_VALUE_BYTES:
        raise EvaluationError("input_limit_exceeded")
    try:
        decode(raw)
    except IngestError as error:
        if error.code == "payload_too_large":
            raise EvaluationError("input_limit_exceeded") from None
        return EvaluationResult("fail", "invalid_json")
    return EvaluationResult("pass")


def evaluate(
    settings: object, candidate: object, *, expected: object = _MISSING
) -> EvaluationResult:
    """Score one candidate. See the module README for types, limits and codes."""
    try:
        config = parse_settings(settings)
        if isinstance(config, ExactMatch):
            if expected is _MISSING:
                raise EvaluationError("missing_expected")
            matched = exact_match(
                candidate, expected, nfc=config.normalization == "nfc"
            )
        elif isinstance(config, BoundedRegex):
            matched = regex_match(config.pattern, candidate)
        else:
            return _json_validity(candidate)
    except EvaluationError as error:
        return EvaluationResult("error", error.code)
    return EvaluationResult("pass" if matched else "fail")
