import json
import runpy
from pathlib import Path

import pytest

from noinxtrace.capture import CaptureDiagnostics, CapturePolicy, _Sanitizer
from noinxtrace.schemas import SpanEvent, build_span

_CONTRACT = runpy.run_path(
    str(Path(__file__).resolve().parents[3] / "docs/contracts/verify.py")
)


@pytest.mark.parametrize("failure", [RecursionError, MemoryError, RuntimeError])
def test_sanitizer_failure_discards_all_content_and_counts_once(
    monkeypatch, caplog, failure
):
    marker = f"NT08_SYNTHETIC_FAILURE_{failure.__name__}"
    calls = []

    class Hostile:
        def __repr__(self):
            calls.append(True)
            raise failure(marker)

        __str__ = __iter__ = __len__ = __repr__

    hostile = Hostile()
    original_visit = _Sanitizer._visit

    def fail_late(self, value, depth, keys=()):
        if value is hostile:
            # Simulate an internal fault after earlier capture classes succeeded.
            raise failure(marker)
        return original_visit(self, value, depth, keys)

    monkeypatch.setattr(_Sanitizer, "_visit", fail_late)
    diagnostics = CaptureDiagnostics()
    policy = CapturePolicy(
        capture_input=True,
        capture_output=True,
        attribute_keys=("detail",),
        event_attribute_keys=("detail",),
    )
    queued = []
    queued.append(
        build_span(
            trace_id="00000000-0000-4000-8000-000000000201",
            span_id="00000000-0000-4000-8000-000000000202",
            parent_span_id=None,
            name="synthetic operation",
            kind="tool",
            status="error",
            started_at="2026-02-01T00:00:00.000000Z",
            duration_ns=0,
            error_class="OperationError",
            error_code="SYNTHETIC_ERROR",
            diagnostics=diagnostics,
            policy=policy,
            input=f"{marker}_INPUT",
            output=f"{marker}_OUTPUT",
            attributes={"detail": f"{marker}_ATTRIBUTE"},
            events=[SpanEvent("event", 0, {"detail": hostile})],
        )
    )

    span = queued[0]
    assert _CONTRACT["conforms"](span, "span")
    batch = {
        "schema_version": 1,
        "batch_id": "00000000-0000-4000-8000-000000000200",
        "spans": queued,
    }
    assert _CONTRACT["validate_batch"](json.dumps(batch).encode("utf-8")) == batch
    assert span["input"] == span["output"] == {"state": "omitted"}
    assert span["events"] == [{"name": "event", "offset_ns": 0}]
    assert "attributes" not in span
    assert span["error"] == {"class": "OperationError", "code": "SYNTHETIC_ERROR"}
    counters = {"sanitizer_drops": diagnostics.sanitizer_drops}
    assert counters == {"sanitizer_drops": 1}
    assert CaptureDiagnostics().sanitizer_drops == 0
    assert all(
        marker not in json.dumps(item) for item in (queued, counters, span["error"])
    )
    assert not caplog.records
    assert marker not in caplog.text
    assert calls == []
