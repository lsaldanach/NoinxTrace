"""Offline deterministic evaluators for authorized dataset case values."""

from app.dataset_validation import MAX_VALUE_BYTES
from app.ingest.decode import decode
from app.ingest.errors import IngestError

from ._exact import exact_match
from ._regex import regex_match
from ._result import ErrorCode, EvaluationError, EvaluationResult
from ._settings import BoundedRegex, ExactMatch, parse_settings

__all__ = [
    "ENGINE_VERSION",
    "ErrorCode",
    "EvaluationResult",
    "evaluate",
    "normalize_settings",
]

# Recorded with every regression run. Raise it with any change that can alter
# a verdict for settings that stay valid, so a run is never compared with a
# baseline produced by different matching rules.
ENGINE_VERSION = 1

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


def normalize_settings(settings: object) -> dict[str, object]:
    """Return strict, fully defaulted settings or raise ValueError.

    A run freezes this form. A pattern the grammar or its limits reject fails
    here, before any case is scored.
    """
    try:
        config = parse_settings(settings)
    except EvaluationError as error:
        raise ValueError(error.code) from None
    normalized = config.model_dump()
    if isinstance(config, BoundedRegex):
        probe = evaluate(normalized, "")
        if probe.status == "error" and probe.code in (
            "invalid_pattern",
            "pattern_limit_exceeded",
        ):
            raise ValueError(probe.code)
    return normalized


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
