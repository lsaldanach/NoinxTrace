"""The action matrix against the table in the security design."""

from pathlib import Path

import pytest

from app.core.authorization import RULES, Action, Credential, Role, is_allowed

THREAT_MODEL = Path(__file__).resolve().parents[3] / "docs" / "THREAT-MODEL.md"

# Expected cells: (ingest key, viewer, operator, admin). "cond" means the matrix
# allows the role only when a further condition holds.
EXPECTED = {
    Action.APPEND_SPANS: (True, False, False, False),
    Action.READ_SUMMARIES: (False, True, True, True),
    Action.READ_CONTENT: (False, False, "cond", "cond"),
    Action.CREATE_DATASET: (False, False, True, True),
    Action.RUN_EVALUATION: (False, False, True, True),
    Action.REQUEST_REPLAY: (False, False, "cond", "cond"),
    Action.MANAGE_KEYS: (False, False, False, True),
    Action.MANAGE_MEMBERS: (False, False, False, True),
    Action.PURGE_DATA: (False, False, False, True),
}


def test_every_action_has_an_expected_row():
    assert set(RULES) == set(Action) == set(EXPECTED)


@pytest.mark.parametrize("action", list(Action))
def test_matrix_cells(action):
    ingest, viewer, operator, admin = EXPECTED[action]
    assert is_allowed(action, Credential.INGEST_KEY) is ingest
    for role, expected in (
        (Role.VIEWER, viewer),
        (Role.OPERATOR, operator),
        (Role.ADMIN, admin),
    ):
        granted = is_allowed(action, Credential.SESSION, role)
        assert granted is (expected is True)
        with_condition = is_allowed(
            action, Credential.SESSION, role, condition_met=True
        )
        assert with_condition is bool(expected)


@pytest.mark.parametrize("action", list(Action))
def test_a_session_without_a_role_is_denied(action):
    assert not is_allowed(action, Credential.SESSION, None)
    assert not is_allowed(action, Credential.SESSION, None, condition_met=True)


@pytest.mark.parametrize("action", [a for a in Action if a is not Action.APPEND_SPANS])
def test_an_ingest_key_can_do_nothing_but_append(action):
    for role in (None, *Role):
        assert not is_allowed(action, Credential.INGEST_KEY, role, condition_met=True)


def test_a_browser_session_cannot_append_spans():
    for role in Role:
        assert not is_allowed(Action.APPEND_SPANS, Credential.SESSION, role)


def test_matrix_matches_the_published_table():
    text = THREAT_MODEL.read_text(encoding="utf-8")
    rows = {
        line.split("|")[1].strip(): [cell.strip() for cell in line.split("|")[2:6]]
        for line in text.splitlines()
        if line.startswith("| ")
        and any(
            line.startswith(f"| {label}")
            for label in (
                "Append spans",
                "Read authorized trace",
                "Read approved message",
                "Create datasets",
                "Request replay",
                "Revoke keys",
            )
        )
    }
    assert len(rows) == 6
    published = {
        Action.APPEND_SPANS: rows["Append spans"],
        Action.READ_SUMMARIES: rows["Read authorized trace and run summaries"],
        Action.READ_CONTENT: rows["Read approved message content"],
        Action.CREATE_DATASET: rows["Create datasets and run local checks"],
        Action.RUN_EVALUATION: rows["Create datasets and run local checks"],
        Action.REQUEST_REPLAY: rows["Request replay or paid judge"],
        Action.MANAGE_KEYS: rows["Revoke keys, manage members, purge data"],
    }
    for action, cells in published.items():
        expected = EXPECTED[action]
        for cell, want in zip(cells, expected, strict=True):
            if want is True:
                assert cell == "Yes"
            elif want == "cond":
                assert cell in {"By policy", "Explicit grant"}
            else:
                assert cell == "—"
