"""Score candidate outputs and compare them with a frozen baseline.

Everything here is pure and offline: no database, no network and no clock
besides a caller-supplied deadline. The denominator is always the dataset
revision's case count, so a missing output or a tombstoned case lowers the
result instead of shrinking the sample.
"""

import json
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from hashlib import sha256

from app.evaluators import ENGINE_VERSION, evaluate, normalize_settings

MAX_EVALUATORS = 3
MAX_REGEX_EVALUATORS = 1

SKIP_TOMBSTONED = "tombstoned"
SKIP_UNREADABLE = "content_unavailable"
SKIP_MISSING = "missing_candidate"

REASONS = ("incomplete", "evaluator_error", "regressed_cases", "below_threshold")


class EvaluationTimeout(Exception):
    """The aggregate CPU allowance for one run ended."""


@dataclass(frozen=True, slots=True)
class Case:
    """One dataset position. Unavailable cases carry the reason they are skipped."""

    position: int
    unavailable: str | None = None
    expected: object = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class Row:
    position: int
    evaluator_index: int
    kind: str
    version: int
    status: str
    code: str | None


@dataclass(frozen=True, slots=True)
class Summary:
    outcome: str
    pass_count: int
    fail_count: int
    error_count: int
    skipped_count: int
    regressed_positions: tuple[int, ...]
    reasons: tuple[str, ...]


def canonical(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def normalize_evaluators(raw: Sequence[object]) -> list[dict[str, object]]:
    """Validate and default the evaluator list or raise ValueError."""
    if not 1 <= len(raw) <= MAX_EVALUATORS:
        raise ValueError("evaluator count")
    normalized = [normalize_settings(item) for item in raw]
    if sum(item["kind"] == "bounded_regex" for item in normalized) > (
        MAX_REGEX_EVALUATORS
    ):
        raise ValueError("regex evaluator count")
    return normalized


def evaluator_digest(evaluators: Sequence[Mapping[str, object]]) -> bytes:
    return sha256(
        canonical({"engine": ENGINE_VERSION, "evaluators": evaluators})
    ).digest()


def candidate_digest(outputs: Mapping[int, object]) -> bytes:
    return sha256(canonical([[key, outputs[key]] for key in sorted(outputs)])).digest()


def evaluate_cases(
    evaluators: Sequence[Mapping[str, object]],
    cases: Iterable[Case],
    outputs: Mapping[int, object],
    *,
    deadline: float,
) -> list[Row]:
    """Return one row per case and evaluator, in position and evaluator order.

    ``deadline`` is a ``time.monotonic()`` value. It is checked before every
    evaluation, so one run cannot hold a worker thread past it by more than a
    single evaluator's step budget.
    """
    rows: list[Row] = []
    for case in sorted(cases, key=lambda item: item.position):
        skipped = case.unavailable
        if skipped is None and case.position not in outputs:
            skipped = SKIP_MISSING
        for index, settings in enumerate(evaluators):
            kind, version = str(settings["kind"]), int(settings["version"])  # type: ignore[call-overload]
            if skipped is not None:
                rows.append(
                    Row(case.position, index, kind, version, "skipped", skipped)
                )
                continue
            if time.monotonic() >= deadline:
                raise EvaluationTimeout
            if kind == "exact_match":
                result = evaluate(
                    settings, outputs[case.position], expected=case.expected
                )
            else:
                result = evaluate(settings, outputs[case.position])
            rows.append(
                Row(case.position, index, kind, version, result.status, result.code)
            )
    return rows


def case_outcomes(rows: Iterable[Row | tuple[int, str]]) -> dict[int, str]:
    """Fold evaluator statuses into one outcome per case.

    A skipped case stays skipped. Otherwise an error outranks a failure, and a
    case passes only when every evaluator passed.
    """
    seen: dict[int, set[str]] = {}
    for row in rows:
        position, status = (row.position, row.status) if isinstance(row, Row) else row
        seen.setdefault(position, set()).add(status)
    outcomes = {}
    for position, statuses in seen.items():
        for name in ("skipped", "error", "fail"):
            if name in statuses:
                outcomes[position] = name
                break
        else:
            outcomes[position] = "pass"
    return outcomes


def summarize(
    case_count: int,
    candidate: Mapping[int, str],
    baseline: Mapping[int, str] | None,
    *,
    min_pass_bp: int,
    max_regressions: int,
) -> Summary:
    """Decide the run against its frozen thresholds and baseline.

    A case regressed when the baseline passed it and the candidate does not.
    Skipped cases count against the denominator and always block a pass.
    """
    counts = {"pass": 0, "fail": 0, "error": 0, "skipped": 0}
    for position in range(1, case_count + 1):
        counts[candidate.get(position, "skipped")] += 1
    regressed = tuple(
        position
        for position in range(1, case_count + 1)
        if baseline is not None
        and baseline.get(position) == "pass"
        and candidate.get(position, "skipped") != "pass"
    )
    reasons = []
    if counts["skipped"]:
        reasons.append("incomplete")
    if counts["error"]:
        reasons.append("evaluator_error")
    if len(regressed) > max_regressions:
        reasons.append("regressed_cases")
    if counts["pass"] * 10_000 < min_pass_bp * case_count:
        reasons.append("below_threshold")
    return Summary(
        "regressed" if reasons else "passed",
        counts["pass"],
        counts["fail"],
        counts["error"],
        counts["skipped"],
        regressed,
        tuple(reasons),
    )
