"""Offline scoring, comparison and request validation for regression runs."""

import time
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from app.evaluation import compare, runs
from app.evaluation.compare import (
    Case,
    EvaluationTimeout,
    Row,
    candidate_digest,
    case_outcomes,
    evaluate_cases,
    evaluator_digest,
    normalize_evaluators,
    summarize,
)
from app.evaluation.validation import RunRequest
from app.evaluators import ENGINE_VERSION

EXACT = {"version": 1, "kind": "exact_match"}
JSON = {"version": 1, "kind": "json_validity"}


def far():
    return time.monotonic() + 60


def request(**overrides):
    body = {
        "dataset_id": str(uuid4()),
        "revision_id": str(uuid4()),
        "candidate": {
            "label": "candidate-a",
            "outputs": [{"position": 1, "output": "a"}],
        },
        "evaluators": [EXACT],
    }
    return RunRequest.model_validate({**body, **overrides})


def test_every_position_and_evaluator_has_a_row_and_skips_keep_the_denominator():
    cases = [
        Case(1, None, "a"),
        Case(2, None, "b"),
        Case(3, compare.SKIP_TOMBSTONED),
        Case(4, None, "d"),
    ]
    rows = evaluate_cases(
        [EXACT, JSON], cases, {1: "a", 2: "x", 3: "c"}, deadline=far()
    )
    assert [(r.position, r.evaluator_index) for r in rows] == [
        (p, i) for p in (1, 2, 3, 4) for i in (0, 1)
    ]
    by_case = {}
    for row in rows:
        by_case.setdefault(row.position, []).append((row.status, row.code))
    assert by_case[1] == [("pass", None), ("fail", "invalid_json")]
    assert by_case[2][0] == ("fail", None)
    # A tombstone wins over a candidate output, and a missing output is skipped.
    assert by_case[3] == [("skipped", "tombstoned")] * 2
    assert by_case[4] == [("skipped", "missing_candidate")] * 2
    assert {row.kind for row in rows} == {"exact_match", "json_validity"}
    assert {row.version for row in rows} == {1}


def test_json_null_is_a_real_reference_and_a_real_output():
    rows = evaluate_cases([EXACT], [Case(1, None, None)], {1: None}, deadline=far())
    assert rows[0].status == "pass"
    missing = evaluate_cases([EXACT], [Case(1, None, None)], {}, deadline=far())
    assert (missing[0].status, missing[0].code) == ("skipped", "missing_candidate")


def test_case_outcome_precedence():
    rows = [
        (1, "pass"),
        (1, "pass"),
        (2, "pass"),
        (2, "fail"),
        (3, "fail"),
        (3, "error"),
        (4, "skipped"),
        (4, "skipped"),
    ]
    assert case_outcomes(rows) == {1: "pass", 2: "fail", 3: "error", 4: "skipped"}
    assert case_outcomes([Row(1, 0, "exact_match", 1, "pass", None)]) == {1: "pass"}


def test_baseline_pass_that_no_longer_passes_is_a_regression():
    candidate = {1: "pass", 2: "fail", 3: "pass", 4: "error"}
    baseline = {1: "pass", 2: "pass", 3: "fail", 4: "pass"}
    summary = summarize(4, candidate, baseline, min_pass_bp=0, max_regressions=0)
    assert summary.regressed_positions == (2, 4)
    assert summary.reasons == ("evaluator_error", "regressed_cases")
    assert summary.outcome == "regressed"
    allowed = summarize(
        4,
        {1: "pass", 2: "fail", 3: "pass", 4: "pass"},
        baseline,
        min_pass_bp=0,
        max_regressions=1,
    )
    assert allowed.regressed_positions == (2,) and allowed.outcome == "passed"


def test_known_failures_in_the_baseline_are_not_regressions():
    summary = summarize(
        2,
        {1: "pass", 2: "fail"},
        {1: "pass", 2: "fail"},
        min_pass_bp=5000,
        max_regressions=0,
    )
    assert summary.regressed_positions == () and summary.outcome == "passed"


def test_missing_and_tombstoned_cases_block_a_pass_and_stay_in_the_denominator():
    summary = summarize(
        4, {1: "pass", 2: "pass", 3: "skipped"}, None, min_pass_bp=0, max_regressions=0
    )
    assert (summary.pass_count, summary.skipped_count) == (2, 2)
    assert summary.reasons == ("incomplete",) and summary.outcome == "regressed"
    # 2 of 4 passing is 5,000 basis points of the full revision, not of 2 evaluated.
    low = summarize(
        4,
        {1: "pass", 2: "pass", 3: "fail", 4: "fail"},
        None,
        min_pass_bp=5001,
        max_regressions=0,
    )
    assert low.reasons == ("below_threshold",)
    assert (
        summarize(
            4,
            {1: "pass", 2: "pass", 3: "fail", 4: "fail"},
            None,
            min_pass_bp=5000,
            max_regressions=0,
        ).outcome
        == "passed"
    )


def test_deadline_stops_scoring_and_never_returns_a_partial_verdict():
    with pytest.raises(EvaluationTimeout):
        evaluate_cases(
            [EXACT], [Case(1, None, "a")], {1: "a"}, deadline=time.monotonic() - 1
        )
    # Cases that need no scoring never consult the clock.
    rows = evaluate_cases([EXACT], [Case(1, compare.SKIP_TOMBSTONED)], {}, deadline=0)
    assert rows[0].status == "skipped"


def test_evaluator_settings_are_frozen_with_defaults_and_bounded():
    assert normalize_evaluators([EXACT]) == [
        {"version": 1, "kind": "exact_match", "normalization": "none"}
    ]
    regex = {"version": 1, "kind": "bounded_regex", "pattern": "a+"}
    for bad in (
        [],
        [EXACT, JSON, EXACT, JSON],
        [{"version": 2, "kind": "exact_match"}],
        [{"version": 1, "kind": "model_judge"}],
        [{"version": 1, "kind": "exact_match", "extra": 1}],
        [{"version": 1, "kind": "bounded_regex", "pattern": "(a"}],
        [{"version": 1, "kind": "bounded_regex", "pattern": "a" * 513}],
        [regex, {**regex, "pattern": "b"}],
        ["exact_match"],
    ):
        with pytest.raises(ValueError):
            normalize_evaluators(bad)
    assert normalize_evaluators([regex, EXACT])[0]["pattern"] == "a+"


def test_digests_bind_engine_settings_and_outputs():
    a = normalize_evaluators([EXACT])
    b = normalize_evaluators([{**EXACT, "normalization": "nfc"}])
    assert evaluator_digest(a) != evaluator_digest(b)
    assert evaluator_digest(a) == evaluator_digest(normalize_evaluators([EXACT]))
    assert candidate_digest({2: "b", 1: "a"}) == candidate_digest({1: "a", 2: "b"})
    assert candidate_digest({1: "a"}) != candidate_digest({1: "b"})
    assert candidate_digest({1: None}) != candidate_digest({})
    assert ENGINE_VERSION >= 1


def test_run_ids_are_stable_per_actor_and_key():
    actor, other = uuid4(), uuid4()
    first = runs.run_id_for(actor, "key-00000001")
    assert first == runs.run_id_for(actor, "key-00000001")
    assert first != runs.run_id_for(actor, "key-00000002")
    assert first != runs.run_id_for(other, "key-00000001")
    assert isinstance(first, UUID)


def test_prepared_request_digest_changes_with_every_frozen_input():
    project, actor = uuid4(), uuid4()
    base = request()
    first = runs.prepare(project, actor, "key-00000001", base, "USD")
    same = runs.prepare(project, actor, "key-00000001", base, "USD")
    assert first.intent.request_digest == same.intent.request_digest
    assert first.intent.ceiling_units == 0 and first.intent.operation == "evaluation"
    assert (first.intent.grant_id, first.intent.source_id) == (
        first.run_id,
        base.revision_id,
    )
    variants = [
        request(dataset_id=str(uuid4()), revision_id=str(base.revision_id)),
        request(revision_id=str(uuid4()), dataset_id=str(base.dataset_id)),
        request(
            dataset_id=str(base.dataset_id),
            revision_id=str(base.revision_id),
            candidate={
                "label": "candidate-b",
                "outputs": [{"position": 1, "output": "a"}],
            },
        ),
        request(
            dataset_id=str(base.dataset_id),
            revision_id=str(base.revision_id),
            candidate={
                "label": "candidate-a",
                "outputs": [{"position": 1, "output": "b"}],
            },
        ),
        request(
            dataset_id=str(base.dataset_id),
            revision_id=str(base.revision_id),
            evaluators=[JSON],
        ),
        request(
            dataset_id=str(base.dataset_id),
            revision_id=str(base.revision_id),
            baseline_run_id=str(uuid4()),
        ),
        request(
            dataset_id=str(base.dataset_id),
            revision_id=str(base.revision_id),
            thresholds={"max_regressions": 1},
        ),
    ]
    digests = {
        runs.prepare(project, actor, "key-00000001", item, "USD").intent.request_digest
        for item in variants
    }
    assert len(digests) == len(variants)
    assert first.intent.request_digest not in digests
    with pytest.raises(runs.InvalidRun):
        runs.prepare(
            project, actor, "key-00000001", request(evaluators=[{"kind": "x"}]), "USD"
        )


@pytest.mark.parametrize(
    "override",
    [
        {"candidate": {"label": "", "outputs": []}},
        {"candidate": {"label": " ", "outputs": []}},
        {"candidate": {"label": "x" * 65, "outputs": []}},
        {"candidate": {"label": "line\nbreak", "outputs": []}},
        {"candidate": {"label": "ok", "outputs": [{"position": 0, "output": "a"}]}},
        {"candidate": {"label": "ok", "outputs": [{"position": 51, "output": "a"}]}},
        {"candidate": {"label": "ok", "outputs": [{"position": 1, "output": "a"}] * 2}},
        {
            "candidate": {
                "label": "ok",
                "outputs": [{"position": i % 50 + 1, "output": "a"} for i in range(51)],
            }
        },
        {
            "candidate": {
                "label": "ok",
                "outputs": [{"position": 1, "output": "sk-" + "a" * 20}],
            }
        },
        {
            "candidate": {
                "label": "ok",
                "outputs": [{"position": 1, "output": {"k": ["Bearer " + "A" * 24]}}],
            }
        },
        {
            "candidate": {
                "label": "ok",
                "outputs": [{"position": 1, "output": "x" * 70_000}],
            }
        },
        {
            "candidate": {
                "label": "ok",
                "outputs": [{"position": 1, "output": [[[[[[[[[1]]]]]]]]]}],
            }
        },
        {
            "candidate": {
                "label": "ok",
                "outputs": [{"position": 1, "output": "a", "extra": 1}],
            }
        },
        {"baseline_run_id": "not-a-uuid"},
        {"revision_id": str(uuid4()).upper()},
        {"thresholds": {"min_pass_bp": 10_001}},
        {"thresholds": {"min_pass_bp": -1}},
        {"thresholds": {"max_regressions": 51}},
        {"thresholds": {"min_pass_bp": True}},
        {"thresholds": {"unknown": 1}},
        {"evaluators": []},
        {"evaluators": [EXACT] * 4},
        {"unknown": 1},
    ],
)
def test_request_validation_rejects(override):
    with pytest.raises(ValidationError):
        request(**override)


def test_request_accepts_the_boundaries():
    body = request(
        candidate={
            "label": "x" * 64,
            "outputs": [{"position": i, "output": None} for i in range(1, 51)],
        },
        thresholds={"min_pass_bp": 0, "max_regressions": 50},
        baseline_run_id=str(uuid4()),
    )
    assert len(body.candidate.outputs) == 50
