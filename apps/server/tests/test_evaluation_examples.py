"""The shipped evaluation example must stay a valid, passing request."""

import time
from pathlib import Path

import pytest

from app.dataset_validation import RevisionRequest
from app.evaluation.compare import (
    Case,
    case_outcomes,
    evaluate_cases,
    normalize_evaluators,
)
from app.evaluation.validation import RunRequest
from app.ingest.decode import decode

EXAMPLES = Path(__file__).resolve().parents[3] / "examples"
# The server image test stage holds the server and docs only.
pytestmark = pytest.mark.skipif(not EXAMPLES.is_dir(), reason="no repository checkout")


def test_the_example_run_passes_the_example_revision():
    revision = RevisionRequest.model_validate(
        decode((EXAMPLES / "evaluation" / "cases.json").read_bytes())
    )
    # The command adds these two IDs from its flags.
    run = RunRequest.model_validate(
        decode((EXAMPLES / "evaluation" / "run.json").read_bytes())
        | {
            "dataset_id": "00000000-0000-4000-8000-000000000001",
            "revision_id": "00000000-0000-4000-8000-000000000002",
        }
    )
    evaluators = normalize_evaluators(run.evaluators)
    assert [item["kind"] for item in evaluators] == [
        "exact_match",
        "json_validity",
        "bounded_regex",
    ]
    rows = evaluate_cases(
        evaluators,
        [
            Case(position, None, case.expected_output)
            for position, case in enumerate(revision.cases, 1)
        ],
        {item.position: item.output for item in run.candidate.outputs},
        deadline=time.monotonic() + 5,
    )
    assert case_outcomes(rows) == {1: "pass", 2: "pass", 3: "pass"}
