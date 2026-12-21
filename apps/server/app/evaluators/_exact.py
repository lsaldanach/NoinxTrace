"""Normalize and compare bounded, decoded dataset values."""

from unicodedata import normalize

from app.dataset_validation import MAX_DEPTH, MAX_VALUE_BYTES
from app.ingest.decode import MAX_SAFE_NUMBER

from ._result import ErrorCode, EvaluationError

MAX_VALUE_NODES = MAX_VALUE_BYTES


class _Value:
    def __init__(self, invalid: ErrorCode, nfc: bool) -> None:
        self.invalid = invalid
        self.nfc = nfc
        self.nodes = MAX_VALUE_NODES
        self.original_bytes = MAX_VALUE_BYTES
        self.normalized_bytes = MAX_VALUE_BYTES

    def _count_node(self) -> None:
        self.nodes -= 1
        if self.nodes < 0:
            raise EvaluationError("input_limit_exceeded")

    def _text(self, value: str, *, key: bool = False) -> str:
        if len(value) > self.original_bytes:
            raise EvaluationError("input_limit_exceeded")
        if "\x00" in value:
            raise EvaluationError(self.invalid)
        try:
            self.original_bytes -= len(value.encode("utf-8"))
        except UnicodeEncodeError:
            raise EvaluationError(self.invalid) from None
        if self.original_bytes < 0:
            raise EvaluationError("input_limit_exceeded")
        result = normalize("NFC", value) if self.nfc and not key else value
        self.normalized_bytes -= len(result.encode("utf-8"))
        if self.normalized_bytes < 0:
            raise EvaluationError("input_limit_exceeded")
        return result

    def convert(self, value: object, depth: int = 0) -> object:
        self._count_node()
        kind = type(value)
        if kind is str:
            return self._text(value)
        if kind is bool:
            # Tag booleans so Python's True == 1 never changes a verdict.
            return (value,)
        if value is None:
            return None
        if kind is int or kind is float:
            if not -MAX_SAFE_NUMBER <= value <= MAX_SAFE_NUMBER:
                raise EvaluationError(self.invalid)
            return value
        if kind is not dict and kind is not list:
            raise EvaluationError(self.invalid)
        if depth == MAX_DEPTH or len(value) > self.nodes:
            raise EvaluationError("input_limit_exceeded")
        if kind is list:
            return [self.convert(item, depth + 1) for item in value]
        result = {}
        for key, item in value.items():
            if type(key) is not str:
                raise EvaluationError(self.invalid)
            self._count_node()
            result[self._text(key, key=True)] = self.convert(item, depth + 1)
        return result


def exact_match(candidate: object, expected: object, *, nfc: bool) -> bool:
    reference = _Value("invalid_expected", nfc).convert(expected)
    answer = _Value("invalid_input", nfc).convert(candidate)
    return answer == reference
