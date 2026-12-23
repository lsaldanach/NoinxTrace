from itertools import repeat
from time import process_time

import pytest

from noinxtrace.capture import (
    _SECRET_TEXT,
    MAX_CAPTURE_DEPTH,
    MAX_CAPTURE_WORK,
    MAX_SPAN_TEXT_BYTES,
    CapturePolicy,
    _Sanitizer,
)


def sanitize(value, budget=MAX_SPAN_TEXT_BYTES):
    return _Sanitizer(budget).envelope(value)


@pytest.mark.parametrize(
    ("value", "bounded"),
    [
        ({str(i): i for i in range(33)}, {str(i): i for i in range(32)}),
        (list(range(65)), list(range(64))),
        ({"x" * 64: 1, "y" * 65: 2}, {"x" * 64: 1}),
        (["🧪" * 4096, "🧪" * 4097], ["🧪" * 4096]),
    ],
)
def test_collection_and_code_point_limits(value, bounded):
    assert sanitize(value) == {"state": "truncated", "value": bounded}
    assert sanitize(bounded) == {"state": "captured", "value": bounded}


def test_utf8_budget_counts_keys_and_values():
    value = {"é": "🧪", "b": "x"}
    assert sanitize(value, 8) == {"state": "captured", "value": value}
    assert sanitize(value, 7) == {"state": "truncated", "value": {"é": "🧪"}}
    assert sanitize("🧪", 3) == {"state": "omitted"}


def test_depth_and_cycles():
    value = 1
    for _ in range(MAX_CAPTURE_DEPTH):
        value = [value]
    assert sanitize(value) == {"state": "captured", "value": value}
    assert sanitize([value])["state"] == "truncated"
    cyclic_list = []
    cyclic_list.append(cyclic_list)
    cyclic_dict = {}
    cyclic_dict["self"] = cyclic_dict
    assert sanitize([cyclic_list, cyclic_dict]) == {
        "state": "truncated",
        "value": [[], {}],
    }
    shared = {"ok": True}
    assert sanitize([shared, shared]) == {
        "state": "captured",
        "value": [shared, shared],
    }


def test_work_limit_stops_wide_and_shared_inputs():
    wide = {str(i): i for i in range(100_000)}
    sanitizer = _Sanitizer(MAX_SPAN_TEXT_BYTES)
    assert sanitizer.envelope(wide)["state"] == "truncated"
    assert MAX_CAPTURE_WORK - sanitizer.work_remaining == 1 + 2 * 32
    assert sanitizer.envelope([wide] * 64)["state"] == "truncated"
    assert sanitizer.work_remaining == 0
    assert sanitizer.envelope("later") == {"state": "omitted"}
    stream = repeat("synthetic-stream", 10_000_000)
    assert sanitize(stream) == {"state": "omitted"}
    assert stream.__length_hint__() == 10_000_000


def test_unknown_objects_subclasses_and_keys_do_not_run_user_code():
    calls = []

    def forbidden(*_args):
        calls.append(True)
        raise AssertionError("synthetic-hostile-hook")

    class Meta(type):
        __eq__ = forbidden

    class Hostile(metaclass=Meta):
        __repr__ = __str__ = __iter__ = __getitem__ = __len__ = __getattr__ = forbidden

    class HostileList(list):
        __iter__ = __len__ = __getitem__ = forbidden

    class HostileDict(dict):
        items = __iter__ = __len__ = __getitem__ = forbidden

    class HostileString(str):
        __repr__ = __str__ = __len__ = encode = forbidden

    class CollidingKey:
        def __hash__(self):
            return hash("safe")

        __eq__ = forbidden

    sanitizer = _Sanitizer(MAX_SPAN_TEXT_BYTES)
    assert sanitizer.attributes({CollidingKey(): 1}, ("safe",)) is None
    assert sanitize(
        [Hostile(), HostileList(), HostileDict(), HostileString(), None]
    ) == {
        "state": "truncated",
        "value": [None],
    }
    assert calls == []


def test_invalid_json_values_are_skipped():
    bound = 2**53 - 1
    value = (
        bound,
        -bound,
        2.5,
        True,
        bound + 1,
        -bound - 1,
        float("nan"),
        float("inf"),
        float("-inf"),
        "\x00",
        "\ud800",
        {1: "dropped", "ok": "kept", "\x00": "dropped", "\udfff": "dropped"},
    )
    assert sanitize(value) == {
        "state": "truncated",
        "value": [bound, -bound, 2.5, True, {"ok": "kept"}],
    }


@pytest.mark.parametrize(
    "value",
    [
        "Bearer SYNTHETIC_BEARER_MARKER",
        "detail=sk_SYNTHETIC_KEY_MARKER",
        "token: SYNTHETIC_ASSIGNMENT_MARKER",
        "eyJSYNTHETIC.SYNTHETIC_JWT_MARKER.synthetic",
        "-----BEGIN PRIVATE KEY----- SYNTHETIC_PEM_MARKER",
        '{"password": "SYNTHETIC_JSON_MARKER"}',
        r"{\"api_key\": \"SYNTHETIC_ESCAPED_MARKER\"}",
        "{'token': 'SYNTHETIC_REPR_MARKER'}",
        "DB_PASSWORD=SYNTHETIC_ENV_MARKER",
        "nxt_" + "0" * 32 + "_synthetic",
        "AKIA" + "A1" * 8,
        "ghp_" + "a1" * 18,
        "xoxb-" + "1234567890",
        "postgres://app:" + "synthetic-pass@db.internal:5432/main",
        "redis://:" + "synthetic-pass@cache.internal:6379/0",
        "see HTTPS://user:" + "synthetic@example.test/x",
        "Authorization: Basic " + "c3ludGhldGljOnZhbHVl",
        "basic\t" + "SyntheticValue",
        "sk_live_" + "a1" * 8,
        "rk_live_" + "a1" * 8,
        "rk_test_" + "a1" * 8,
    ],
)
def test_value_patterns_mask_the_whole_string(value):
    assert sanitize(value) == {"state": "masked"}
    assert sanitize([value]) == {"state": "captured", "value": ["[masked]"]}


@pytest.mark.parametrize(
    "value",
    [
        "reset the password today",
        '{"total_tokens": 5}',
        "a secretary: here",
        "a basic understanding of search",
        "Basic JavaScript",
        "http://host:8080/a@b",
        "https://example.com/path",
        "https://example.test/path?next=a@b",
        "ssh://git@example.test/repo",
        "mailto:someone@example.test",
        "note: someone@example.test",
        "rk_live is not a key",
    ],
)
def test_ordinary_text_is_kept(value):
    assert sanitize(value) == {"state": "captured", "value": value}


@pytest.mark.parametrize(
    "key",
    [
        "passwd",
        "DB_Passwd",
        "credential",
        "credentials",
        "private_key",
        "Private-Key",
        "session_id",
        "sessionId",
    ],
)
def test_values_under_secret_keys_are_masked(key):
    nested = {"outer": [{key: {"user": "synthetic"}}], "author": "kept"}
    assert sanitize(nested) == {
        "state": "captured",
        "value": {"outer": [{key: "[masked]"}], "author": "kept"},
    }
    assert sanitize({key: "x"}) == {"state": "captured", "value": {key: "[masked]"}}


@pytest.mark.parametrize(
    ("prefix", "repeated"),
    [
        ("", "a"),
        ("", "a+"),
        ("", "a."),
        ("", "eyJ-"),
        ("basic ", "A"),
        ("", "basic "),
        ("", "://"),
        ("", "x:"),
        ("", "x://:pass/"),
        ("a://", "a:"),
    ],
)
def test_secret_scan_is_fast_on_near_misses(prefix, repeated):
    # Longer than any captured string, so superlinear backtracking would show.
    text = (prefix + repeated * 65_536)[:65_536]
    started = process_time()
    matched = _SECRET_TEXT.search(text)
    elapsed = process_time() - started
    assert matched is None
    assert elapsed < 0.5, f"took {elapsed:.3f} CPU seconds"


@pytest.mark.parametrize(
    "options",
    [
        {"version": True},
        {"version": 0},
        {"version": 65_536},
        {"capture_input": 1},
        {"attribute_keys": ["hint"]},
        {"event_attribute_keys": ("_Pro-jectId",)},
    ],
)
def test_invalid_policy_is_rejected(options):
    with pytest.raises(ValueError, match="invalid capture"):
        CapturePolicy(**options)
