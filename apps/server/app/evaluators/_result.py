"""Public outcome types and internal, content-free evaluator failures."""

from dataclasses import dataclass
from typing import Literal

type ErrorCode = Literal[
    "invalid_settings",
    "unsupported_version",
    "invalid_input",
    "invalid_expected",
    "missing_expected",
    "input_limit_exceeded",
    "invalid_pattern",
    "pattern_limit_exceeded",
    "regex_budget_exhausted",
]


@dataclass(frozen=True, slots=True)
class EvaluationResult:
    status: Literal["pass", "fail", "error"]
    code: ErrorCode | Literal["invalid_json"] | None = None


class EvaluationError(Exception):
    def __init__(self, code: ErrorCode) -> None:
        super().__init__(code)
        self.code = code
