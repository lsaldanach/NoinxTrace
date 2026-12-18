import json
import runpy
from pathlib import Path

import pytest

from noinxtrace.capture import (
    MAX_CAPTURE_DEPTH,
    MAX_SPAN_TEXT_BYTES,
    CaptureDiagnostics,
    CapturePolicy,
)
from noinxtrace.schemas import SpanEvent, build_span

_CONTRACT = runpy.run_path(
    str(Path(__file__).resolve().parents[3] / "docs/contracts/verify.py")
)
_BATCH_ID = "00000000-0000-4000-8000-000000000100"
_METADATA = {
    "trace_id": "00000000-0000-4000-8000-000000000101",
    "span_id": "00000000-0000-4000-8000-000000000102",
    "parent_span_id": None,
    "name": "synthetic operation",
    "kind": "tool",
    "status": "success",
    "started_at": "2026-02-01T00:00:00.000000Z",
    "duration_ns": 32,
}


def _validate_wire(span):
    assert _CONTRACT["conforms"](span, "span")
    batch = {"schema_version": 1, "batch_id": _BATCH_ID, "spans": [span]}
    raw = json.dumps(batch, allow_nan=False, ensure_ascii=False).encode("utf-8")
    assert _CONTRACT["validate_batch"](raw) == batch


def _build(**options):
    span = build_span(**({**_METADATA, "diagnostics": CaptureDiagnostics()} | options))
    _validate_wire(span)
    return span


@pytest.mark.parametrize(
    ("policy", "enabled"),
    [
        (CapturePolicy(), set()),
        (CapturePolicy(version=2, capture_input=True), {"input"}),
        (CapturePolicy(version=3, capture_output=True), {"output"}),
        (CapturePolicy(version=4, attribute_keys=("allowed",)), {"attributes"}),
        (CapturePolicy(version=5, event_attribute_keys=("allowed",)), {"event"}),
    ],
)
def test_each_content_class_requires_its_own_opt_in(policy, enabled):
    queued = []
    queued.append(
        _build(
            policy=policy,
            input="NT08_SYNTHETIC_PROMPT",
            output="NT08_SYNTHETIC_OUTPUT",
            attributes={
                "allowed": "NT08_SYNTHETIC_ATTRIBUTE",
                "extra": "NT08_UNLISTED_SPAN",
            },
            events=[
                SpanEvent(
                    "event",
                    0,
                    {"allowed": "NT08_SYNTHETIC_EVENT", "extra": "NT08_UNLISTED_EVENT"},
                )
            ],
        )
    )
    span = queued[0]
    assert span["capture_policy_version"] == policy.version
    assert span["events"][0]["name"] == "event"
    for field in ("input", "output", "attributes"):
        assert (field in span) == (field in enabled)
    assert ("attributes" in span["events"][0]) == ("event" in enabled)
    serialized = json.dumps(queued)
    for label, field in (
        ("PROMPT", "input"),
        ("OUTPUT", "output"),
        ("ATTRIBUTE", "attributes"),
        ("EVENT", "event"),
    ):
        assert (f"NT08_SYNTHETIC_{label}" in serialized) == (field in enabled)
    assert "NT08_UNLISTED_" not in serialized


def test_recursive_masking_and_reserved_keys_follow_the_contract():
    policy = CapturePolicy(
        capture_input=True,
        capture_output=True,
        attribute_keys=("detail",),
        event_attribute_keys=("detail",),
    )
    reserved = (
        "project_id",
        "_Te-na_ntName",
        "Principal_ID",
        "Actor_ID",
        "Permiſſion",
        "PriceEstimate",
        "CoﬆEstimate",
        "Budget",
        "Job_State",
        "Is-Ad_min",
    )
    blocked = {key: "NT08_SYNTHETIC_RESERVED" for key in reserved}
    for key in reserved:
        assert not _CONTRACT["conforms"](
            {**_METADATA, "capture_policy_version": 1, "attributes": {key: 0}}, "span"
        )
    raw = {
        "detail": [
            {
                **blocked,
                "Authorization": "NT08_SYNTHETIC_AUTH",
                "api_key": "NT08_SYNTHETIC_API",
                "nested": [{"password": "NT08_SYNTHETIC_PASSWORD"}],
                "request_headers": {"other": "NT08_SYNTHETIC_HEADER"},
                "environ": {"other": "NT08_SYNTHETIC_ENV"},
                "is_admin_hint": True,
            }
        ]
    }
    span = _build(
        policy=policy,
        input=raw,
        output="prefix Bearer NT08_SYNTHETIC_BEARER suffix",
        attributes=raw,
        events=[SpanEvent("event", 3, raw)],
    )
    clean = {
        "detail": [
            {
                "Authorization": "[masked]",
                "api_key": "[masked]",
                "nested": [{"password": "[masked]"}],
                "is_admin_hint": True,
            }
        ]
    }
    assert span["input"] == {"state": "truncated", "value": clean}
    assert span["output"] == {"state": "masked"}
    assert span["attributes"] == span["events"][0]["attributes"] == clean
    assert "NT08_SYNTHETIC_" not in json.dumps(span)
    assert span == _build(
        policy=policy,
        input=raw,
        output="prefix Bearer NT08_SYNTHETIC_BEARER suffix",
        attributes=raw,
        events=[SpanEvent("event", 3, raw)],
    )
    assert _build(policy=policy, input=clean)["input"]["value"] == clean


def test_deepest_captured_value_passes_full_batch_validation():
    value = 1
    for _ in range(MAX_CAPTURE_DEPTH - 1):
        value = [value]
    attributes = {"detail": value}
    policy = CapturePolicy(capture_input=True, event_attribute_keys=("detail",))
    span = _build(
        policy=policy, input=attributes, events=[SpanEvent("event", 0, attributes)]
    )
    assert span["input"] == {"state": "captured", "value": attributes}
    assert span["events"][0]["attributes"] == attributes
    assert _build(policy=policy, input=[attributes])["input"]["state"] == "truncated"


def test_queued_span_is_detached_from_caller_owned_containers():
    policy = CapturePolicy(capture_input=True, event_attribute_keys=("detail",))
    raw = {"detail": ["kept"]}
    events = [SpanEvent("event", 32, raw)]
    span = _build(policy=policy, input=raw, events=events)
    raw["detail"].append("NT08_SYNTHETIC_POST_ENQUEUE")
    events.clear()
    assert span["input"]["value"] == {"detail": ["kept"]}
    assert span["events"] == [
        {"name": "event", "offset_ns": 32, "attributes": {"detail": ["kept"]}}
    ]
    _validate_wire(span)


def test_shared_span_byte_budget_includes_metadata_and_later_capture():
    policy = CapturePolicy(
        capture_output=True, attribute_keys=("hint",), event_attribute_keys=("hint",)
    )
    options = {"policy": policy, "events": [SpanEvent("event", 0, {"hint": "later"})]}
    baseline = _build(**options)
    del baseline["events"][0]["attributes"]
    remaining = (
        MAX_SPAN_TEXT_BYTES
        - _CONTRACT["text_bytes"](baseline)
        - len("outputstatetruncatedvalue")
    )
    text = "🧪" * (remaining // 4)
    # Every source string fits the code point cap while the list fills the byte budget.
    chunks = [text[i : i + 4096] for i in range(0, len(text), 4096)]
    chunks.append("x" * (remaining % 4))
    full = _build(**options, output=chunks, attributes={"hint": "later"})
    assert full["output"] == {"state": "captured", "value": chunks}
    overflow = _build(**options, output=[*chunks, "x"], attributes={"hint": "later"})
    assert overflow["output"] == {"state": "truncated", "value": chunks}
    assert _CONTRACT["text_bytes"](overflow) == MAX_SPAN_TEXT_BYTES
    assert "attributes" not in overflow and "attributes" not in overflow["events"][0]


def test_maximum_metadata_and_ordered_equal_event_offsets():
    events = [SpanEvent(f"{i:02}" + "🧪" * 126, i // 2) for i in range(32)]
    span = _build(
        name="🧪" * 128,
        provider="p" * 64,
        model="m" * 128,
        input_tokens=2_147_483_647,
        output_tokens=0,
        duration_ns=86_400_000_000_000,
        events=events,
        policy=CapturePolicy(version=65_535, capture_input=True),
        error_class="E" * 128,
        error_code="SAFE_CODE",
        input=None,
    )
    assert span["events"] == [
        {"name": event.name, "offset_ns": event.offset_ns} for event in events
    ]
    assert span["input"] == {"state": "captured", "value": None}
    assert span["usage"] == {"input_tokens": 2_147_483_647, "output_tokens": 0}
    assert span["error"]["code"] == "SAFE_CODE"


@pytest.mark.parametrize(
    "options",
    [
        {"events": [SpanEvent("event", 0)] * 33},
        {"events": [SpanEvent("event", -1)]},
        {"events": [SpanEvent("event", 33)]},
        {"events": [SpanEvent("event", 2), SpanEvent("event", 1)]},
        {"events": [SpanEvent("event", True)]},
        {"events": [SpanEvent("x" * 129, 0)]},
        {"events": [SpanEvent("unsafe\x7f", 0)]},
        {"name": "x" * 129},
        {"provider": "x" * 65},
        {"model": "x" * 129},
        {"provider": ""},
        {"model": "\ud800"},
        {"name": "unsafe\n"},
        {"parent_span_id": _METADATA["span_id"]},
        {"trace_id": "NT08_SYNTHETIC_INVALID_ID"},
        {"started_at": "2026-02-29T00:00:00.000000Z"},
        {"started_at": "2026-02-01T00:00:60.000000Z"},
        {"duration_ns": 86_400_000_000_001},
        {"duration_ns": -1},
        {"input_tokens": 2_147_483_648},
        {"output_tokens": -1},
        {"input_tokens": 1.0},
        {"error_code": "NT08_SYNTHETIC_UNSAFE error message"},
    ],
)
def test_invalid_metadata_is_rejected_before_enqueue(options):
    queued = []
    with pytest.raises(ValueError, match="^invalid ") as caught:
        queued.append(_build(**options))
    assert queued == []
    assert "NT08_SYNTHETIC_" not in str(caught.value)
