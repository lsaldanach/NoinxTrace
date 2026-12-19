import json
import logging
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, asdict
from importlib import import_module
from queue import Queue
from threading import Barrier, Event

import pytest

import noinxtrace
from noinxtrace.capture import CaptureDiagnostics, CapturePolicy, _Sanitizer
from noinxtrace.diagnostics import ExporterDiagnostics, configure_warnings
from noinxtrace.exporter import TransportError, TransportResponse
from noinxtrace.schemas import build_span

_diagnostics_module = import_module("noinxtrace.diagnostics")
_REQUEST_ID = "00000000-0000-4000-8000-000000000037"


class ScriptedTransport:
    def __init__(self, *steps):
        self.steps = deque(steps)
        self.bodies = []

    def send(self, body, timeout):
        self.bodies.append(body)
        step = self.steps.popleft()
        if isinstance(step, Exception):
            raise step
        return step(body) if callable(step) else step


def ack(body, *, duplicates=0):
    batch = json.loads(body)
    return TransportResponse(
        200,
        json.dumps(
            {
                "batch_id": batch["batch_id"],
                "accepted": len(batch["spans"]) - duplicates,
                "duplicates": duplicates,
            }
        ).encode(),
    )


def reply(status, code, request_id=_REQUEST_ID, **extra):
    return TransportResponse(
        status, json.dumps({"code": code, "request_id": request_id, **extra}).encode()
    )


@pytest.fixture
def use_exporter():
    exporters = []

    def configure(transport, **options):
        exporter = noinxtrace.BatchExporter(
            transport,
            noinxtrace.ExporterConfig(max_batch_age=60, flush_at_exit=False, **options),
            sleep=lambda delay: None,
            jitter=lambda: 0,
        )
        exporters.append(exporter)
        noinxtrace.init(exporter)
        return exporter

    yield configure
    noinxtrace.init()
    for exporter in exporters:
        exporter.shutdown(2)


def test_snapshot_and_lifecycle_include_only_missing_scope_events(use_exporter):
    exporter = use_exporter(ScriptedTransport(ack))
    before = noinxtrace.diagnostics()
    noinxtrace.log_event("synthetic out-of-scope event")

    @noinxtrace.observe()
    def operation():
        for _ in range(33):
            noinxtrace.log_event("synthetic in-scope event")

    operation()
    flushed = noinxtrace.flush(2)
    assert isinstance(flushed, ExporterDiagnostics)
    assert flushed.dropped_no_scope == before.dropped_no_scope + 1
    assert flushed.acked_spans == 1
    assert before.received_spans == 0
    with pytest.raises(FrozenInstanceError):
        flushed.dropped_no_scope = 0
    closed = noinxtrace.shutdown(2)
    assert type(closed) is type(flushed) is type(exporter.diagnostics())
    assert closed.closed and noinxtrace.diagnostics() == closed

    noinxtrace.init()
    assert noinxtrace.diagnostics().dropped_no_scope == closed.dropped_no_scope
    assert noinxtrace.diagnostics().acked_spans == 0


@pytest.mark.parametrize(
    ("max_items", "max_bytes", "item_drops", "byte_drops"),
    [(1, 1000, 1, 0), (2, 2, 0, 1), (1, 2, 1, 1)],
)
def test_queue_limit_breakdown(
    use_exporter, max_items, max_bytes, item_drops, byte_drops
):
    exporter = use_exporter(
        ScriptedTransport(ack), max_queue_spans=max_items, max_queue_bytes=max_bytes
    )
    exporter.emit({})
    exporter.emit({})
    snapshot = noinxtrace.diagnostics()
    assert snapshot.pending_spans == snapshot.dropped_queue_full == 1
    assert snapshot.dropped_queue_items == item_drops
    assert snapshot.dropped_queue_bytes == byte_drops
    assert snapshot.received_spans == snapshot.pending_spans + snapshot.dropped_spans
    assert noinxtrace.flush(2).acked_spans == 1


def test_concurrent_increments_and_reads(use_exporter):
    exporter = use_exporter(ScriptedTransport(ack), max_queue_spans=1)
    exporter.emit({})
    before = noinxtrace.diagnostics()
    ready = Barrier(16, timeout=5)

    def run():
        ready.wait()
        for _ in range(100):
            exporter.emit({})
            noinxtrace.log_event("synthetic out-of-scope event")
            snapshot = noinxtrace.diagnostics()
            assert snapshot.dropped_queue_items == snapshot.dropped_queue_full
            assert snapshot.received_spans == snapshot.dropped_spans + 1

    with ThreadPoolExecutor(max_workers=16) as threads:
        list(threads.map(lambda _: run(), range(16)))
    after = noinxtrace.diagnostics()
    assert after.dropped_queue_full == after.dropped_queue_items == 1600
    assert after.dropped_queue_bytes == 0
    assert after.dropped_no_scope - before.dropped_no_scope == 1600
    assert noinxtrace.flush(2).acked_spans == 1


@pytest.mark.parametrize("lost_reply", [False, True])
def test_transient_retry_reuses_batch_and_records_no_loss(use_exporter, lost_reply):
    first = TransportError("network") if lost_reply else reply(429, "rate_limited")
    transport = ScriptedTransport(
        first, lambda body: ack(body, duplicates=int(lost_reply))
    )
    exporter = use_exporter(transport)
    exporter.emit({})
    snapshot = noinxtrace.flush(2)
    assert snapshot.retries == snapshot.acked_spans == 1
    assert snapshot.duplicate_spans == int(lost_reply)
    assert (
        snapshot.dropped_spans
        == snapshot.failed_rate_limited
        == snapshot.failed_network
        == 0
    )
    assert len(transport.bodies) == 2 and transport.bodies[0] == transport.bodies[1]


def test_rate_limit_exhaustion_counts_loss_once_after_two_retries(use_exporter):
    transport = ScriptedTransport(*[reply(429, "rate_limited")] * 3)
    exporter = use_exporter(transport, max_attempts=3)
    exporter.emit({})
    exporter.emit({})
    snapshot = noinxtrace.flush(2)
    assert snapshot.retries == 2
    assert snapshot.dropped_retry_exhausted == snapshot.failed_rate_limited == 2
    assert snapshot.acked_spans == snapshot.pending_spans == 0
    assert len(transport.bodies) == 3 and len(set(transport.bodies)) == 1


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (reply(400, "malformed_json"), "malformed_json"),
        (reply(409, "span_conflict"), "span_conflict"),
        (reply(413, "payload_too_large"), "payload_too_large"),
        (reply(415, "unsupported_media_type"), "unsupported_media_type"),
        (reply(422, "invalid_batch"), "invalid_batch"),
        (reply(422, "unsupported_schema_version"), "unsupported_schema_version"),
        (reply(429, "rate_limited"), "rate_limited"),
        (reply(503, "temporarily_unavailable"), "temporarily_unavailable"),
        (TransportError("network"), "network"),
        (TimeoutError("synthetic failure"), "timeout"),
        (TransportResponse(200, b"{}"), "protocol"),
    ],
)
def test_terminal_delivery_failures_count_spans_by_safe_reason(
    use_exporter, response, reason
):
    exporter = use_exporter(ScriptedTransport(response), max_attempts=1)
    exporter.emit({})
    exporter.emit({})
    snapshot = noinxtrace.flush(2)
    state = asdict(snapshot)
    assert {
        key: value
        for key, value in state.items()
        if key.startswith("failed_") and value
    } == {f"failed_{reason}": 2}
    assert snapshot.dropped_spans == 2
    assert snapshot.pending_spans == snapshot.retries == 0
    assert not snapshot.suspended


@pytest.mark.parametrize(
    ("status", "reason"), [(401, "unauthenticated"), (403, "forbidden")]
)
def test_invalid_credentials_suspend_and_classify_in_flight_batch(
    use_exporter, status, reason
):
    transport = ScriptedTransport(reply(status, reason))
    exporter = use_exporter(transport, max_batch_spans=1)
    # Hold the worker's condition until both items are queued.
    with exporter._cv:
        exporter.emit({})
        exporter.emit({})
    snapshot = noinxtrace.flush(2)
    assert snapshot.suspended
    assert snapshot.pending_spans == snapshot.retries == 0
    assert snapshot.dropped_rejected == snapshot.dropped_suspended == 1
    assert getattr(snapshot, f"failed_{reason}") == 1
    exporter.emit({})
    assert noinxtrace.diagnostics().dropped_suspended == 2
    assert len(transport.bodies) == 1


@pytest.fixture
def warning_records(monkeypatch):
    dispatcher = _diagnostics_module._WarningDispatcher()
    monkeypatch.setattr(_diagnostics_module, "_warnings", dispatcher)
    records = Queue()
    logger = logging.getLogger("noinxtrace")
    handler = logging.Handler()
    handler.emit = records.put
    logger.addHandler(handler)
    try:
        yield records
    finally:
        configure_warnings(False)
        logger.removeHandler(handler)


def test_warnings_are_opt_in_and_rate_limited_per_reason(monkeypatch, warning_records):
    now = [0.0]
    monkeypatch.setattr(_diagnostics_module, "monotonic", lambda: now[0])
    noinxtrace.log_event("synthetic, warnings disabled")
    assert warning_records.empty()
    configure_warnings()
    before = noinxtrace.diagnostics().dropped_no_scope
    noinxtrace.log_event("synthetic first event")
    first = warning_records.get(timeout=2)
    assert first.name == "noinxtrace" and first.levelno == logging.WARNING
    assert first.args == ("no_scope", 1, "-")
    now[0] = 59.0
    noinxtrace.log_event("synthetic rate-limited event")
    _diagnostics_module._record_capture_loss("sanitizer")
    assert warning_records.get(timeout=2).args == ("sanitizer", 1, "-")
    assert warning_records.empty()
    now[0] = 60.0
    noinxtrace.log_event("synthetic after cooldown")
    assert warning_records.get(timeout=2).args == first.args
    assert noinxtrace.diagnostics().dropped_no_scope == before + 3


def test_blocked_or_raising_log_handler_cannot_block_counters(
    monkeypatch, warning_records
):
    started, release = Event(), Event()
    logger = logging.getLogger("noinxtrace")

    def slow_handler(*args):
        started.set()
        release.wait(5)
        raise RuntimeError("synthetic handler failure")

    monkeypatch.setattr(logger, "warning", slow_handler)
    configure_warnings()
    noinxtrace.log_event("synthetic initial event")
    try:
        assert started.wait(2)
        before = noinxtrace.diagnostics()

        def record_and_read():
            noinxtrace.log_event("synthetic event while handler blocks")
            return noinxtrace.diagnostics()

        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                after = pool.submit(record_and_read).result(timeout=2)
            finally:
                release.set()
        assert after.dropped_no_scope == before.dropped_no_scope + 1
    finally:
        release.set()


@pytest.mark.parametrize(
    ("code", "request_id"),
    [
        ("span_conflict", "NT37_NON_UUID_REQUEST_MARKER"),
        ("NT37_UNRECOGNIZED_CODE_MARKER", _REQUEST_ID),
        ("span_conflict", [_REQUEST_ID]),
    ],
)
def test_only_matching_contract_errors_supply_a_warning_request_id(
    use_exporter, warning_records, code, request_id
):
    configure_warnings()
    exporter = use_exporter(ScriptedTransport(reply(409, code, request_id)))
    exporter.emit({})
    assert noinxtrace.flush(2).failed_span_conflict == 1
    assert warning_records.get(timeout=2).args == ("span_conflict", 1, "-")


def test_no_capture_or_credentials_in_snapshots_or_log_records(
    monkeypatch, use_exporter, warning_records
):
    markers = {
        source: f"NT37_SYNTHETIC_{source.upper()}_MARKER"
        for source in (
            "span",
            "captured",
            "header",
            "exception",
            "body",
            "code",
            "invalid_id",
        )
    }
    configure_warnings()
    capture = CaptureDiagnostics()

    def fail_sanitizer(*args):
        raise ValueError(markers["exception"])

    monkeypatch.setattr(_Sanitizer, "envelope", fail_sanitizer)
    before = noinxtrace.diagnostics()
    span = build_span(
        trace_id="00000000-0000-4000-8000-000000000001",
        span_id="00000000-0000-4000-8000-000000000002",
        parent_span_id=None,
        name=markers["span"],
        kind="custom",
        status="success",
        started_at="2026-01-01T00:00:00.000000Z",
        duration_ns=0,
        policy=CapturePolicy(capture_input=True),
        diagnostics=capture,
        input={"headers": {"Authorization": f"Bearer {markers['header']}"}},
    )
    assert capture.sanitizer_drops == 1
    assert span["input"] == {"state": "omitted"}
    span["output"] = {"state": "captured", "value": markers["captured"]}
    snapshots = [noinxtrace.diagnostics()]
    assert snapshots[0].dropped_sanitizer == before.dropped_sanitizer + 1

    transport = ScriptedTransport(
        TransportError(markers["exception"]),
        reply(422, markers["code"], markers["invalid_id"], detail=markers["body"]),
        reply(401, "unauthenticated", detail=markers["body"]),
    )
    # Exercise the real HTTP wrapper without sockets. It receives synthetic
    # credentials through headers and an untrusted Retry-After and error body.
    http = noinxtrace.HttpTransport("http://127.0.0.1:9", markers["header"])
    sent_headers = []

    class LocalConnection:
        def request(self, method, path, *, body, headers):
            sent_headers.append(headers)
            self.response = transport.send(body, 0)
            self.status = self.response.status

        def getresponse(self):
            return self

        def read(self, size):
            return self.response.body[:size]

        def getheader(self, name):
            return markers["header"]

        def close(self):
            pass

    monkeypatch.setattr(http, "_connection", lambda timeout: LocalConnection())
    monkeypatch.setattr(http, "_open", lambda deadline: LocalConnection())
    exporter = use_exporter(http, max_attempts=1)
    for _ in range(3):
        exporter.emit(span)
        snapshots.append(noinxtrace.flush(2))
    snapshots.append(noinxtrace.shutdown(2))

    records = [warning_records.get(timeout=2) for _ in range(4)]
    assert {record.args for record in records} == {
        ("sanitizer", 1, "-"),
        ("transport", 1, "-"),
        ("invalid_batch", 1, "-"),
        ("unauthenticated", 1, _REQUEST_ID),
    }
    assert all(
        record.exc_info is None and record.stack_info is None for record in records
    )
    inspected = [asdict(snapshot) for snapshot in snapshots]
    inspected.extend(
        vars(record) | {"rendered": record.getMessage()} for record in records
    )
    assert all(marker not in repr(inspected) for marker in markers.values())
    assert len(sent_headers) == 3
    assert sent_headers[0]["Authorization"] == f"Bearer {markers['header']}"
    assert markers["span"].encode() in transport.bodies[0]
    assert markers["captured"].encode() in transport.bodies[0]
