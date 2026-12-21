"""Synthetic fixtures for the offline NT-25 evaluator boundary."""

from dataclasses import asdict

import pytest

from app.dataset_validation import MAX_DEPTH, MAX_VALUE_BYTES, SyntheticCase
from app.evaluators import EvaluationResult, _regex, evaluate

EXACT = {"version": 1, "kind": "exact_match"}
JSON = {"version": 1, "kind": "json_validity"}


def regex(pattern, candidate):
    return evaluate(
        {"version": 1, "kind": "bounded_regex", "pattern": pattern}, candidate
    )


@pytest.mark.parametrize(
    "settings, code",
    [
        (None, "invalid_settings"),
        ('{"version":1,"kind":"json_validity"}', "invalid_settings"),
        ({"kind": "exact_match"}, "invalid_settings"),
        ({**EXACT, "version": "1"}, "invalid_settings"),
        ({**EXACT, "version": True}, "invalid_settings"),
        ({**EXACT, "version": 1.0}, "invalid_settings"),
        ({**EXACT, "version": 0}, "unsupported_version"),
        ({**EXACT, "version": 2}, "unsupported_version"),
        ({**EXACT, "kind": "fixture_kind"}, "invalid_settings"),
        ({**EXACT, "kind": ["exact_match"]}, "invalid_settings"),
        ({**EXACT, "normalization": "NFKC"}, "invalid_settings"),
        ({**EXACT, "normalization": False}, "invalid_settings"),
        ({**EXACT, "pattern": "fixture"}, "invalid_settings"),
        ({**EXACT, "ignored": "fixture"}, "invalid_settings"),
        ({**JSON, "normalization": "nfc"}, "invalid_settings"),
        ({"version": 1, "kind": "bounded_regex"}, "invalid_settings"),
        ({"version": 1, "kind": "bounded_regex", "pattern": 5}, "invalid_settings"),
    ],
)
def test_versioned_settings_are_strict(settings, code):
    assert evaluate(settings, "null") == EvaluationResult("error", code)


def test_exact_match_uses_the_nt24_expected_value():
    case = SyntheticCase.model_validate(
        {
            "provenance": "synthetic",
            "input": {"question": "When does the library open?"},
            "expected_output": {"open": True, "hours": ["09:00", "18:00"]},
        }
    )
    candidate = {"hours": ["09:00", "18:00"], "open": True}
    assert evaluate(EXACT, candidate, expected=case.expected_output).status == "pass"
    for candidate in (
        {"hours": ["18:00", "09:00"], "open": True},
        {"hours": ["09:00", "18:00"], "open": 1},
        "09:00",
    ):
        assert (
            evaluate(EXACT, candidate, expected=case.expected_output).status == "fail"
        )
    assert evaluate(EXACT, 1.0, expected=1).status == "pass"
    assert evaluate(EXACT, "09:00", expected="09:00").status == "pass"
    assert evaluate(EXACT, None, expected=None).status == "pass"
    assert evaluate(EXACT, None) == EvaluationResult("error", "missing_expected")


def test_exact_match_normalizes_string_values_only():
    nfc = {**EXACT, "normalization": "nfc"}
    composed = "\u00e9"
    decomposed = "e\u0301"
    assert evaluate(EXACT, decomposed, expected=composed).status == "fail"
    assert evaluate(nfc, [decomposed], expected=[composed]).status == "pass"
    assert evaluate(nfc, {decomposed: 1}, expected={composed: 1}).status == "fail"
    for actual, expected in (
        (" A\n", " A"),
        ("ABC", "abc"),
        ("\u0646\u202e\u0648", "\u0646\u0648"),
        ("\uff21", "A"),
    ):
        assert evaluate(nfc, actual, expected=expected).status == "fail"
    assert evaluate(nfc, "\u0646\u0648", expected="\u0646\u0648").status == "pass"


def test_exact_match_rejects_invalid_values_without_coercing():
    class _NonDataType(type):
        def __eq__(self, other):
            raise AssertionError("type comparison must not call user code")

    class _NonData(metaclass=_NonDataType):
        pass

    for value in ("\ud800", {"\udfff": 0}, "\x00", float("nan"), 2**53, _NonData()):
        assert evaluate(EXACT, value, expected="fixture") == EvaluationResult(
            "error", "invalid_input"
        )
        assert evaluate(EXACT, "fixture", expected=value) == EvaluationResult(
            "error", "invalid_expected"
        )


def test_exact_match_bounds_depth_nodes_and_bytes():
    nested = "[" * MAX_DEPTH + "null" + "]" * MAX_DEPTH
    depth_ok = None
    for _ in range(MAX_DEPTH):
        depth_ok = [depth_ok]
    assert evaluate(EXACT, depth_ok, expected=depth_ok).status == "pass"
    assert evaluate(JSON, nested).status == "pass"
    cyclic = []
    cyclic.append(cyclic)
    at_limit = "\u00e9" * (MAX_VALUE_BYTES // 2)
    assert evaluate(EXACT, at_limit, expected=at_limit).status == "pass"
    for value in (
        [depth_ok],
        cyclic,
        [None] * MAX_VALUE_BYTES,
        [at_limit, "x"],
        {at_limit: "x"},
    ):
        assert evaluate(EXACT, value, expected=None) == EvaluationResult(
            "error", "input_limit_exceeded"
        )
    nfc = {**EXACT, "normalization": "nfc"}
    # U+0344 expands to two combining marks in NFC.
    assert evaluate(nfc, "\u0344" * (MAX_VALUE_BYTES // 2), expected=None) == (
        EvaluationResult("error", "input_limit_exceeded")
    )


@pytest.mark.parametrize(
    "value",
    [
        "",
        "true false",
        '{"marker":}',
        "[0,]",
        '{"marker":1,"marker":2}',
        r'{"outer":[{"k":1,"\u006b":2}]}',
        "[NaN]",
        "[Infinity,-Infinity]",
        "1e9999",
        str(2**53),
        "1" * 5000,
        '"\ud800"',
        r'"\ud800"',
        r'{"\udfff":true}',
        r'"\u0000"',
        "\ufeffnull",
    ],
)
def test_malformed_json_is_an_invalid_answer(value):
    assert evaluate(JSON, value) == EvaluationResult("fail", "invalid_json")


@pytest.mark.parametrize(
    "value",
    [
        "null",
        "true",
        "  1.5\t\r\n",
        str(2**53 - 1),
        r'"\ud83d\udc08"',
        '{"\u00e9":1,"e\u0301":2}',
        r'{"x":"[{{{{{{{{{{{{{{{{{[\\\"","y":"\u0646\u202e\u0648"}',
        "[" * 16 + "]" * 16,
        '"' + "\u00e9" * ((MAX_VALUE_BYTES - 2) // 2) + '"',
    ],
)
def test_strict_json_accepts_complete_documents_without_normalizing(value):
    assert evaluate(JSON, value) == EvaluationResult("pass")


def test_json_byte_and_nesting_limits():
    for value in (
        " " * (MAX_VALUE_BYTES + 1),
        ' "' + "\u00e9" * (MAX_VALUE_BYTES // 2) + '"',
        "[" * 17 + "]" * 17,
        "[" * 50_000,
    ):
        assert evaluate(JSON, value) == EvaluationResult(
            "error", "input_limit_exceeded"
        )
    assert evaluate(JSON, None) == EvaluationResult("error", "invalid_input")


@pytest.mark.parametrize(
    "pattern, value, match",
    [
        ("^(ab|c){1,3}[0-9]?$", "abcab9", True),
        ("^(ab|c){1,3}[0-9]?$", "abcabcab9", False),
        ("a|bc", "xxbc", False),
        ("a{0,2}a", "aaa", True),
        ("a{0,2}a", "aaaa", False),
        ("(ab){2}", "abab", True),
        ("(ab){2}", "ab", False),
        ("(ab){0}", "", True),
        ("(|a)*", "aaaa", True),
        ("(()|^)*$", "", True),
        ("", "a", False),
        ("a*$", "aaaa\n", False),
        ("a^", "a", False),
        (r"[^a-z\]\-]\.\t\\", "9.\t\\", True),
        (r"[^a-z\]\-]\.\t\\", "a.\t\\", False),
        (".", "\n", False),
        (".", "\r", True),
        (".", "\U0001f408", True),
        ("[éè]", "e\u0301", False),
        ("[\u0620-\u064a]+", "\u0646\u0648", True),
        ("\u0646\u202e\u0648", "\u0646\u0648", False),
    ],
)
def test_regex_grammar_and_full_match(pattern, value, match):
    assert regex(pattern, value) == EvaluationResult("pass" if match else "fail")


@pytest.mark.parametrize(
    "pattern",
    [
        r"(a)\1",
        "(?=a)",
        "(?<=a)",
        "(?i)a",
        "(?:a)",
        r"\w",
        "\\",
        "\udfff",
        "\x00",
        "(",
        ")",
        "[abc",
        "[]",
        "[z-a]",
        "[a-]",
        "a{1,}",
        "a{2,1}",
        "a{١}",
        "a{1",
        "a++",
        "a*?",
        "*a",
    ],
)
def test_regex_rejects_unsupported_or_invalid_syntax(pattern):
    assert regex(pattern, "fixture") == EvaluationResult("error", "invalid_pattern")


@pytest.mark.parametrize(
    "pattern",
    [
        "x" * (_regex.MAX_PATTERN_CHARS + 1),
        "a" * _regex.MAX_PATTERN_NODES,
        "(" * 17 + "a" + ")" * 17,
        "[" + "x" * 33 + "]",
        "a{33}",
        "(a{32}){32}",
        "(((){32}){32}){32}",
    ],
)
def test_regex_rejects_excessive_patterns_and_expansion(pattern):
    assert regex(pattern, "") == EvaluationResult("error", "pattern_limit_exceeded")


def test_regex_bounds_the_utf8_input():
    value = "\u0646" * (_regex.MAX_INPUT_BYTES // 2)
    assert regex(".+", value).status == "pass"
    assert regex(".+", value + "\u0646") == EvaluationResult(
        "error", "input_limit_exceeded"
    )
    for value in (123, "\ud800", "\x00"):
        assert regex(".", value) == EvaluationResult("error", "invalid_input")


def test_regex_nested_quantifiers_and_duplicate_alternatives_finish_within_budget():
    value = "a" * (_regex.MAX_INPUT_BYTES - 1)
    assert regex("(a+)+$", value) == EvaluationResult("pass")
    assert regex("(a+)+$", value + "x") == EvaluationResult("fail")
    assert regex("(a|a)*b", value) == EvaluationResult("fail")
    assert regex("(a|a)*b", value + "b") == EvaluationResult("pass")
    assert regex("((a?)*)*b", value) == EvaluationResult("fail")


def test_regex_step_budget_is_an_error_at_a_deterministic_boundary(monkeypatch):
    value = "a" * _regex.MAX_INPUT_BYTES
    for _ in range(2):
        assert regex("([a-z]{1,32})*b", value) == EvaluationResult(
            "error", "regex_budget_exhausted"
        )
    # One class instruction, two charged ranges, then one accept instruction.
    monkeypatch.setattr(_regex, "MATCH_STEP_BUDGET", 3)
    assert regex("[a-bc-d]", "a") == EvaluationResult("error", "regex_budget_exhausted")
    monkeypatch.setattr(_regex, "MATCH_STEP_BUDGET", 4)
    assert regex("[a-bc-d]", "a") == EvaluationResult("pass")


def test_failures_never_return_or_log_case_or_setting_details(caplog):
    marker = "fixture-text-for-redaction"
    outcomes = (
        (evaluate({**EXACT, "extra": marker}, marker), "error", "invalid_settings"),
        (regex(f"(?={marker})", marker), "error", "invalid_pattern"),
        (evaluate(JSON, '{"value":' + marker), "fail", "invalid_json"),
        (evaluate(EXACT, marker, expected={marker: b"x"}), "error", "invalid_expected"),
    )
    for result, status, code in outcomes:
        assert asdict(result) == {"status": status, "code": code}
        assert marker not in repr(result)
    assert not caplog.records
