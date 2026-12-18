import asyncio
import json
import os
import pickle
import re
import socket
import ssl
import subprocess
import sys
import threading
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import noinxtrace
from noinxtrace import BatchExporter, ExporterConfig, HttpTransport, init, observe
from noinxtrace.capture import CaptureDiagnostics
from noinxtrace.exporter import TransportError, TransportResponse
from noinxtrace.schemas import build_span
from noinxtrace.sink import InMemorySink

KEY = "nxt_synthetic0_not-a-real-secret-value"
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
SDK_ROOT = str(Path(__file__).resolve().parents[1])


def span(index, padding=0):
    value = {
        "trace_id": "00000000-0000-4000-8000-0000000000aa",
        "span_id": f"00000000-0000-4000-8000-{index:012d}",
        "parent_span_id": None,
        "name": f"operation {index}",
        "kind": "custom",
        "status": "success",
        "started_at": "2026-01-05T17:32:01.123456Z",
        "duration_ns": 1000,
        "capture_policy_version": 1,
    }
    if padding:
        value["attributes"] = {"filler": "x" * padding}
    return value


def encoded_size(value):
    return len(json.dumps(value, separators=(",", ":")).encode())


def ack_for(body, duplicates=0):
    batch = json.loads(body)
    count = len(batch["spans"])
    reply = {
        "batch_id": batch["batch_id"],
        "accepted": count - duplicates,
        "duplicates": duplicates,
    }
    return TransportResponse(200, json.dumps(reply).encode())


class RecordingTransport:
    """Scripted in-process transport. Items are responses, exceptions or callables."""

    def __init__(self, script=()):
        self.script = deque(script)
        self.bodies = []
        self.timeouts = []
        self.delivered = threading.Event()

    def send(self, body, timeout):
        self.bodies.append(body)
        self.timeouts.append(timeout)
        try:
            step = self.script.popleft() if self.script else None
            if isinstance(step, BaseException):
                raise step
            if callable(step):
                step = step(body)
            return ack_for(body) if step is None else step
        finally:
            self.delivered.set()

    def batches(self):
        return [json.loads(body) for body in self.bodies]


class GateTransport(RecordingTransport):
    """Blocks every send until released, to hold the worker busy."""

    def __init__(self):
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()

    def send(self, body, timeout):
        self.entered.set()
        self.release.wait(20)
        return super().send(body, timeout)


def make(transport, **options):
    sleeps = []
    config = {"max_batch_age": 30.0}
    config.update(options)
    exporter = BatchExporter(
        transport,
        ExporterConfig(**config),
        sleep=sleeps.append,
        jitter=lambda: 0.5,
    )
    return exporter, sleeps


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeIngest:
    """Loopback HTTP double that records requests and commits spans by ID."""

    def __init__(self, script=(), default="ok", key=KEY):
        self.script = deque(script)
        self.default = default
        self.requests = []
        self.committed = {}
        self._lock = threading.Lock()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def reply(self, status, payload, headers=()):
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for name, value in headers:
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                with owner._lock:
                    mode = owner.script.popleft() if owner.script else owner.default
                    owner.requests.append(
                        {
                            "path": self.path,
                            "headers": dict(self.headers),
                            "body": body,
                            "mode": mode,
                        }
                    )
                if self.headers.get("Authorization") != f"Bearer {key}":
                    return self.reply(401, {"code": "unauthenticated"})
                if mode == "429":
                    return self.reply(
                        429, {"code": "rate_limited"}, [("Retry-After", "0")]
                    )
                if mode in ("500", "503"):
                    return self.reply(int(mode), {"code": "temporarily_unavailable"})
                if mode == "redirect":
                    return self.reply(302, {}, [("Location", "/elsewhere")])
                if mode == "garbage":
                    self.send_response(200)
                    self.send_header("Content-Length", "8")
                    self.end_headers()
                    self.wfile.write(b"not json")
                    return
                batch = json.loads(body)
                with owner._lock:
                    new = [
                        s for s in batch["spans"] if s["span_id"] not in owner.committed
                    ]
                    for item in batch["spans"]:
                        owner.committed.setdefault(item["span_id"], item)
                if mode == "lost":
                    self.close_connection = True
                    return
                self.reply(
                    200,
                    {
                        "batch_id": batch["batch_id"],
                        "accepted": len(new),
                        "duplicates": len(batch["spans"]) - len(new),
                    },
                )

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self.thread.start()

    @property
    def endpoint(self):
        return f"http://127.0.0.1:{self.server.server_address[1]}/v1/ingest"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def closed_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


# -- configuration and endpoint rules ----------------------------------------


@pytest.mark.parametrize(
    "options",
    [
        {"max_queue_spans": 0},
        {"max_queue_spans": True},
        {"max_queue_bytes": 0},
        {"max_batch_spans": 101},
        {"max_batch_bytes": 500_001},
        {"max_batch_bytes": 100},
        {"max_batch_bytes": 2048, "max_span_bytes": 4096},
        {"max_attempts": 0},
        {"max_batch_age": 0},
        {"request_timeout": float("nan")},
        {"delivery_deadline": float("inf")},
        {"backoff_base": -1},
        {"flush_at_exit": "yes"},
    ],
)
def test_invalid_config_is_rejected(options):
    with pytest.raises(ValueError, match="invalid exporter config"):
        ExporterConfig(**options)


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://ingest.example.test/v1/ingest",
        "http://127.0.0.1:9/v1/ingest",
        "http://localhost:9/v1/ingest",
        "http://[::1]:9/v1/ingest",
        "HTTP://LOCALHOST/",
    ],
)
def test_allowed_endpoints(endpoint):
    assert HttpTransport(endpoint, KEY)


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://ingest.example.test/v1/ingest",
        "http://127.0.0.1.example.test/v1/ingest",
        "ftp://127.0.0.1/v1/ingest",
        "https://user:pass-marker@ingest.example.test/v1/ingest",
        "https://ingest.example.test/v1/ingest?token=query-marker",
        "https://ingest.example.test/v1/ingest#fragment-marker",
        "https://ingest.example.test:notaport/v1/ingest",
        "https://ingest.example.test/a b",
        "https:///v1/ingest",
        "",
    ],
)
def test_unsafe_endpoints_are_rejected_without_echo(endpoint):
    with pytest.raises(ValueError) as raised:
        HttpTransport(endpoint, KEY)
    text = str(raised.value) + repr(raised.value)
    assert KEY not in text
    for marker in ("pass-marker", "query-marker", "fragment-marker", "example.test"):
        assert marker not in text


def test_insecure_remote_http_needs_explicit_flag():
    transport = HttpTransport("http://ingest.example.test/", KEY, allow_insecure=True)
    assert repr(transport) == "HttpTransport(http://ingest.example.test:80)"


@pytest.mark.parametrize(
    "key", ["", "has space", "line\nbreak", "caf\u00e9", "x" * 257]
)
def test_invalid_ingest_key_is_rejected_without_echo(key):
    with pytest.raises(ValueError) as raised:
        HttpTransport("https://ingest.example.test/", key)
    if key:
        assert key not in str(raised.value)


def test_remote_transport_verifies_certificates():
    transport = HttpTransport("https://ingest.example.test/v1/ingest", KEY)
    assert transport._context.verify_mode == ssl.CERT_REQUIRED
    assert transport._context.check_hostname is True
    connection = transport._connection(3.0)
    assert connection.__class__.__name__ == "HTTPSConnection"
    assert connection.timeout == 3.0
    local = HttpTransport("http://127.0.0.1:9/", KEY)
    assert local._context is None
    assert local._connection(1.0).__class__.__name__ == "HTTPConnection"


def test_key_is_absent_from_every_representation():
    transport = HttpTransport("https://ingest.example.test/v1/ingest", KEY)
    exporter, _ = make(RecordingTransport())
    try:
        exporter.emit(span(1))
        diagnostics = exporter.flush(5)
        for value in (transport, exporter, diagnostics, ExporterConfig()):
            assert KEY not in repr(value)
            assert KEY not in str(value)
    finally:
        exporter.shutdown(2)
    with pytest.raises(TypeError) as raised:
        pickle.dumps(transport)
    assert KEY not in str(raised.value)


def test_transport_failure_text_never_reaches_diagnostics():
    class Leaky:
        def send(self, body, timeout):
            raise RuntimeError(f"Authorization: Bearer {KEY}")

    exporter, _ = make(Leaky(), max_attempts=2)
    try:
        exporter.emit(span(1))
        diagnostics = exporter.flush(5)
    finally:
        exporter.shutdown(2)
    assert diagnostics.dropped_retry_exhausted == 1
    assert diagnostics.last_error == "transport"
    assert KEY not in repr(diagnostics)


# -- bounds -------------------------------------------------------------------


def test_full_queue_drops_without_blocking_and_counts():
    gate = GateTransport()
    exporter, _ = make(gate, max_queue_spans=3, max_batch_age=0.01)
    try:
        for index in range(10):
            exporter.emit(span(index))
            if index == 0:
                assert gate.entered.wait(10)
        diagnostics = exporter.diagnostics()
        assert diagnostics.pending_spans == 3
        assert diagnostics.dropped_queue_full == 7
        assert diagnostics.received_spans == 10
    finally:
        gate.release.set()
        exporter.shutdown(5)
    final = exporter.diagnostics()
    assert final.acked_spans == 3
    assert final.received_spans == final.acked_spans + final.dropped_spans


def test_queue_byte_bound_is_enforced():
    gate = GateTransport()
    size = encoded_size(span(0, padding=300))
    exporter, _ = make(gate, max_queue_bytes=size * 3 + size // 2)
    try:
        for index in range(8):
            exporter.emit(span(index, padding=300))
        diagnostics = exporter.diagnostics()
        assert diagnostics.pending_bytes <= size * 3 + size // 2
        assert diagnostics.dropped_queue_full == 5
    finally:
        gate.release.set()
        exporter.shutdown(5)


def test_oversized_and_unencodable_spans_are_dropped_not_raised():
    transport = RecordingTransport()
    exporter, _ = make(transport, max_batch_bytes=4096, max_span_bytes=2048)
    try:
        exporter.emit(span(1, padding=3000))
        exporter.emit({"value": object()})
        exporter.emit({"value": float("nan")})
        exporter.emit({"value": "\ud800"})
        exporter.emit(span(2))
        diagnostics = exporter.flush(5)
    finally:
        exporter.shutdown(2)
    assert diagnostics.dropped_oversized == 1
    assert diagnostics.dropped_invalid == 3
    assert diagnostics.acked_spans == 1
    assert diagnostics.received_spans == 5


def test_batches_respect_span_count_and_are_stable():
    transport = RecordingTransport()
    exporter, _ = make(transport, max_batch_spans=3, max_batch_age=30.0)
    try:
        for index in range(7):
            exporter.emit(span(index))
        exporter.flush(10)
    finally:
        exporter.shutdown(2)
    batches = transport.batches()
    assert sorted(len(batch["spans"]) for batch in batches) == [1, 3, 3]
    assert len({batch["batch_id"] for batch in batches}) == 3
    sent = [item["span_id"] for batch in batches for item in batch["spans"]]
    assert sorted(sent) == sorted(span(index)["span_id"] for index in range(7))


def test_batches_respect_byte_limit():
    transport = RecordingTransport()
    exporter, _ = make(transport, max_batch_bytes=1024, max_span_bytes=1024)
    try:
        for index in range(6):
            exporter.emit(span(index, padding=300))
        exporter.flush(10)
    finally:
        exporter.shutdown(2)
    batches = transport.batches()
    assert sum(len(batch["spans"]) for batch in batches) == 6
    for batch in batches:
        assert sum(encoded_size(item) for item in batch["spans"]) <= 1024
        assert 1 <= len(batch["spans"]) <= 2


def test_batch_age_sends_a_partial_batch_without_flush():
    transport = RecordingTransport()
    exporter, _ = make(transport, max_batch_age=0.05)
    try:
        exporter.emit(span(1))
        assert transport.delivered.wait(10)
    finally:
        exporter.shutdown(2)
    assert len(transport.batches()[0]["spans"]) == 1


def test_batch_body_matches_the_v1_envelope_for_built_spans():
    built = build_span(
        trace_id="00000000-0000-4000-8000-0000000000aa",
        span_id="00000000-0000-4000-8000-000000000001",
        parent_span_id=None,
        name="synthetic",
        kind="tool",
        status="success",
        started_at="2026-01-05T17:32:01.123456Z",
        duration_ns=5,
        diagnostics=CaptureDiagnostics(),
        input={"query": "synthetic"},
    )
    transport = RecordingTransport()
    exporter, _ = make(transport)
    try:
        exporter.emit(built)
        exporter.flush(5)
    finally:
        exporter.shutdown(2)
    (batch,) = transport.batches()
    assert set(batch) == {"schema_version", "batch_id", "spans"}
    assert batch["schema_version"] == 1 and type(batch["schema_version"]) is int
    assert UUID.fullmatch(batch["batch_id"])
    assert batch["spans"] == [built]


# -- retries ------------------------------------------------------------------


def test_transient_failures_retry_identical_batch_with_jittered_backoff():
    transport = RecordingTransport([TransportResponse(503), TransportError("timeout")])
    exporter, sleeps = make(transport, backoff_base=0.5, backoff_cap=8.0)
    try:
        exporter.emit(span(1))
        diagnostics = exporter.flush(10)
    finally:
        exporter.shutdown(2)
    assert len(transport.bodies) == 3
    assert len(set(transport.bodies)) == 1
    assert sleeps == [0.25, 0.5]
    assert diagnostics.retries == 2 and diagnostics.acked_spans == 1
    assert diagnostics.dropped_spans == 0


def test_backoff_is_capped_and_full_jitter_is_within_bounds():
    transport = RecordingTransport([TransportResponse(500)] * 3)
    sleeps = []
    exporter = BatchExporter(
        transport,
        ExporterConfig(
            max_batch_age=0.05,
            max_attempts=4,
            backoff_base=3.0,
            backoff_cap=5.0,
            delivery_deadline=600.0,
        ),
        sleep=sleeps.append,
        jitter=lambda: 1.0,
    )
    try:
        exporter.emit(span(1))
        exporter.flush(10)
    finally:
        exporter.shutdown(2)
    assert sleeps == [3.0, 5.0, 5.0]
    assert all(0 <= delay <= 5.0 for delay in sleeps)


def test_exhausted_attempts_count_a_loss_and_release_the_queue():
    transport = RecordingTransport([TransportResponse(503)] * 5)
    exporter, _ = make(transport, max_attempts=3)
    try:
        exporter.emit(span(1))
        exporter.emit(span(2))
        diagnostics = exporter.flush(10)
    finally:
        exporter.shutdown(2)
    assert diagnostics.dropped_retry_exhausted >= 1
    assert diagnostics.pending_spans == 0
    assert diagnostics.last_error == "server_error"
    assert diagnostics.received_spans == diagnostics.dropped_spans + (
        diagnostics.acked_spans
    )


def test_retry_after_is_honored_and_bounded():
    transport = RecordingTransport(
        [
            TransportResponse(429, retry_after="3"),
            TransportResponse(429, retry_after="99999"),
            TransportResponse(429, retry_after="Wed, 21 Oct 2026 07:28:00 GMT"),
        ]
    )
    exporter, sleeps = make(transport, max_retry_after=10.0, delivery_deadline=600.0)
    try:
        exporter.emit(span(1))
        exporter.flush(10)
    finally:
        exporter.shutdown(2)
    assert sleeps[0] == 3.0
    assert sleeps[1] == 10.0
    assert sleeps[2] < 3.0


def test_delivery_deadline_stops_retries_with_an_injected_clock():
    clock = FakeClock()
    transport = RecordingTransport([TransportResponse(503)] * 10)
    exporter = BatchExporter(
        transport,
        ExporterConfig(
            max_batch_age=0.05,
            delivery_deadline=1.0,
            request_timeout=5.0,
            backoff_base=0.6,
            max_attempts=10,
        ),
        clock=clock,
        sleep=clock.advance,
        jitter=lambda: 1.0,
    )
    try:
        exporter.emit(span(1))
        diagnostics = exporter.flush(10)
    finally:
        exporter.shutdown(2)
    assert len(transport.bodies) == 2
    assert transport.timeouts[0] == 1.0
    assert abs(transport.timeouts[1] - 0.4) < 1e-9
    assert diagnostics.dropped_retry_exhausted == 1


@pytest.mark.parametrize("status", [400, 404, 409, 413, 415, 422])
def test_client_errors_stop_retrying_without_suspending(status):
    transport = RecordingTransport([TransportResponse(status)])
    exporter, sleeps = make(transport)
    try:
        exporter.emit(span(1))
        diagnostics = exporter.flush(10)
        exporter.emit(span(2))
        later = exporter.flush(10)
    finally:
        exporter.shutdown(2)
    assert diagnostics.dropped_rejected == 1 and diagnostics.suspended is False
    assert sleeps == []
    assert later.acked_spans == 1


@pytest.mark.parametrize("status", [401, 403])
def test_invalid_credentials_suspend_export(status):
    transport = RecordingTransport([TransportResponse(status)])
    exporter, sleeps = make(transport)
    try:
        exporter.emit(span(1))
        diagnostics = exporter.flush(10)
        assert diagnostics.suspended is True
        assert diagnostics.last_error == "unauthenticated"
        for index in range(2, 5):
            exporter.emit(span(index))
        later = exporter.diagnostics()
    finally:
        exporter.shutdown(2)
    assert len(transport.bodies) == 1
    assert sleeps == []
    assert later.dropped_suspended == 3 and later.dropped_rejected == 1
    assert later.received_spans == later.dropped_spans


@pytest.mark.parametrize(
    "reply",
    [
        TransportResponse(200, b"not json"),
        TransportResponse(200, b"[]"),
        TransportResponse(200, b"{}"),
        TransportResponse(200, b'{"batch_id":"x","accepted":1,"duplicates":0}'),
        TransportResponse(200, b"x" * (16 * 1024 + 1)),
        TransportResponse(204),
        TransportResponse(302),
        TransportResponse(307),
        TransportResponse(100),
    ],
)
def test_malformed_success_and_redirects_are_protocol_failures(reply):
    transport = RecordingTransport([lambda body: reply])
    exporter, sleeps = make(transport)
    try:
        exporter.emit(span(1))
        diagnostics = exporter.flush(10)
    finally:
        exporter.shutdown(2)
    assert len(transport.bodies) == 1
    assert diagnostics.dropped_protocol == 1
    assert diagnostics.acked_spans == 0
    assert sleeps == []


def test_ack_count_and_batch_id_must_match():
    def wrong_count(body):
        batch = json.loads(body)
        return TransportResponse(
            200,
            json.dumps(
                {"batch_id": batch["batch_id"], "accepted": 2, "duplicates": 0}
            ).encode(),
        )

    transport = RecordingTransport([wrong_count])
    exporter, _ = make(transport)
    try:
        exporter.emit(span(1))
        diagnostics = exporter.flush(10)
    finally:
        exporter.shutdown(2)
    assert diagnostics.dropped_protocol == 1


@pytest.mark.parametrize(
    "failure", [TransportError("tls"), TimeoutError(), OSError(), RuntimeError()]
)
def test_any_transport_exception_is_retried_then_counted(failure):
    transport = RecordingTransport([failure])
    exporter, _ = make(transport)
    try:
        exporter.emit(span(1))
        diagnostics = exporter.flush(10)
    finally:
        exporter.shutdown(2)
    assert diagnostics.acked_spans == 1 and diagnostics.retries == 1


def test_invalid_transport_response_is_retried():
    transport = RecordingTransport([lambda body: object()])
    exporter, _ = make(transport)
    try:
        exporter.emit(span(1))
        diagnostics = exporter.flush(10)
    finally:
        exporter.shutdown(2)
    assert diagnostics.acked_spans == 1 and diagnostics.retries == 1


# -- lifecycle ----------------------------------------------------------------


def test_flush_is_bounded_when_the_transport_is_stuck():
    gate = GateTransport()
    exporter, _ = make(gate, max_batch_age=0.01)
    try:
        exporter.emit(span(1))
        assert gate.entered.wait(10)
        diagnostics = exporter.flush(0.05)
        assert diagnostics.pending_spans == 1
        gate.release.set()
        assert exporter.flush(10).pending_spans == 0
    finally:
        gate.release.set()
        exporter.shutdown(2)


def test_flush_with_nothing_pending_returns_immediately():
    exporter, _ = make(RecordingTransport())
    assert exporter.flush(0).pending_spans == 0
    assert exporter.shutdown(0).closed is True


def test_shutdown_drains_then_refuses_new_spans():
    transport = RecordingTransport()
    exporter, _ = make(transport, max_batch_age=30.0)
    for index in range(10):
        exporter.emit(span(index))
    diagnostics = exporter.shutdown(10)
    assert diagnostics.closed and diagnostics.acked_spans == 10
    exporter.emit(span(99))
    again = exporter.shutdown(1)
    assert again.dropped_closed == 1 and again.received_spans == 11


def test_shutdown_deadline_bounds_a_stuck_transport():
    gate = GateTransport()
    exporter, _ = make(gate, max_queue_spans=10, max_batch_age=0.01)
    try:
        exporter.emit(span(1))
        assert gate.entered.wait(10)
        exporter.emit(span(2))
        diagnostics = exporter.shutdown(0.05)
        assert diagnostics.closed
        assert diagnostics.dropped_shutdown == 1
        assert exporter._thread.daemon is True
    finally:
        gate.release.set()
        exporter._thread.join(10)
    assert not exporter._thread.is_alive()


def test_shutdown_interrupts_retry_backoff():
    transport = RecordingTransport([TransportResponse(503)] * 10)
    exporter = BatchExporter(
        transport,
        ExporterConfig(
            max_batch_age=0.05,
            backoff_base=3000.0,
            backoff_cap=3000.0,
            delivery_deadline=3600.0,
        ),
        jitter=lambda: 1.0,
    )
    exporter.emit(span(1))
    assert transport.delivered.wait(10)
    exporter.shutdown(0.5)
    exporter._thread.join(10)
    assert not exporter._thread.is_alive()
    assert exporter.diagnostics().dropped_shutdown == 1


def test_emit_never_raises_into_the_caller():
    exporter, _ = make(RecordingTransport())

    def broken(_span):
        raise RuntimeError("synthetic internal failure")

    exporter._accept = broken
    try:
        exporter.emit(span(1))
        assert exporter.diagnostics().internal_errors == 1
        del exporter._accept
        exporter._ensure_thread_locked = lambda: False
        exporter.emit(span(2))
        assert exporter.diagnostics().dropped_closed == 1
    finally:
        del exporter._ensure_thread_locked
        exporter.shutdown(2)


def test_concurrent_emitters_conserve_every_span():
    transport = RecordingTransport()
    exporter, _ = make(transport, max_queue_spans=50, max_batch_spans=10)

    def work(offset):
        for index in range(200):
            exporter.emit(span(offset * 1000 + index))

    threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    try:
        exporter.flush(20)
    finally:
        diagnostics = exporter.shutdown(10)
    assert diagnostics.received_spans == 1600
    assert diagnostics.pending_spans == 0
    assert diagnostics.received_spans == diagnostics.acked_spans + (
        diagnostics.dropped_spans
    )
    sent = sum(len(batch["spans"]) for batch in transport.batches())
    assert sent == diagnostics.acked_spans


# -- fork and exit ------------------------------------------------------------


def test_reinitialization_replaces_locks_and_discards_inherited_work():
    exporter, _ = make(RecordingTransport(), max_batch_age=30.0)
    exporter._ensure_thread_locked = lambda: True
    for index in range(4):
        exporter.emit(span(index))
    assert exporter.diagnostics().pending_spans == 4
    old_lock = exporter._cv
    holder_ready, holder_done = threading.Event(), threading.Event()

    def hold_lock():
        with old_lock:
            holder_ready.set()
            holder_done.wait(20)

    holder = threading.Thread(target=hold_lock, daemon=True)
    holder.start()
    assert holder_ready.wait(10)
    try:
        exporter._reinit_after_fork()
        diagnostics = exporter.diagnostics()
        assert exporter._cv is not old_lock
        assert diagnostics.pending_spans == 0 and diagnostics.dropped_fork == 4
        assert diagnostics.received_spans == diagnostics.dropped_spans
        del exporter._ensure_thread_locked
        exporter.emit(span(10))
        assert exporter.flush(10).acked_spans == 1
    finally:
        holder_done.set()
        exporter.shutdown(2)


def test_pid_change_without_hook_reinitializes_lazily():
    exporter, _ = make(RecordingTransport(), max_batch_age=30.0)
    exporter._ensure_thread_locked = lambda: True
    exporter.emit(span(1))
    del exporter._ensure_thread_locked
    exporter._pid = -1
    try:
        exporter.emit(span(2))
        diagnostics = exporter.flush(10)
        assert diagnostics.dropped_fork == 1 and diagnostics.acked_spans == 1
    finally:
        exporter.shutdown(2)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="fork is unavailable")
def test_forked_child_gets_fresh_state_and_its_own_thread():
    gate = GateTransport()
    exporter, _ = make(gate, max_queue_spans=10, max_batch_age=0.01)
    read_end, write_end = os.pipe()
    try:
        for index in range(3):
            exporter.emit(span(index))
            if index == 0:
                assert gate.entered.wait(10)
        pid = os.fork()
        if pid == 0:
            code = 1
            try:
                import signal

                signal.alarm(30)
                os.close(read_end)
                child_transport = RecordingTransport()
                exporter._transport = child_transport
                before = exporter.diagnostics()
                exporter.emit(span(50))
                exporter.emit(span(51))
                after = exporter.flush(10)
                report = {
                    "pending_before": before.pending_spans,
                    "dropped_fork": before.dropped_fork,
                    "acked": after.acked_spans,
                    "sent": sum(len(b["spans"]) for b in child_transport.batches()),
                }
                os.write(write_end, json.dumps(report).encode())
                code = 0
            finally:
                os._exit(code)
        os.close(write_end)
        write_end = -1
        chunks = []
        while True:
            chunk = os.read(read_end, 4096)
            if not chunk:
                break
            chunks.append(chunk)
        _, status = os.waitpid(pid, 0)
        assert status == 0
        report = json.loads(b"".join(chunks))
        assert report == {"pending_before": 0, "dropped_fork": 3, "acked": 2, "sent": 2}
    finally:
        os.close(read_end)
        if write_end != -1:
            os.close(write_end)
        gate.release.set()
        exporter.shutdown(5)
    assert exporter.diagnostics().acked_spans == 3


def exit_script(flush_at_exit):
    return (
        "import sys, os\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from noinxtrace import BatchExporter, ExporterConfig, HttpTransport, init, observe\n"
        "transport = HttpTransport(sys.argv[2], os.environ['SYNTHETIC_INGEST_KEY'])\n"
        "config = ExporterConfig(max_batch_age=300.0, "
        f"flush_at_exit={flush_at_exit})\n"
        "init(BatchExporter(transport, config))\n"
        "@observe()\n"
        "def operation():\n"
        "    return 1\n"
        "operation()\n"
    )


def run_exit_script(ingest, flush_at_exit):
    env = {**os.environ, "SYNTHETIC_INGEST_KEY": KEY}
    subprocess.run(
        [sys.executable, "-c", exit_script(flush_at_exit), SDK_ROOT, ingest.endpoint],
        env=env,
        check=True,
        timeout=60,
    )


def test_exit_hook_delivers_pending_spans():
    ingest = FakeIngest()
    try:
        run_exit_script(ingest, True)
        assert len(ingest.committed) == 1
        assert len(ingest.requests) == 1
    finally:
        ingest.close()


def test_exit_hook_can_be_disabled():
    ingest = FakeIngest()
    try:
        run_exit_script(ingest, False)
        assert ingest.requests == []
    finally:
        ingest.close()


# -- real HTTP over loopback ---------------------------------------------------


def exporter_for(ingest, key=KEY, **options):
    options.setdefault("max_batch_age", 30.0)
    options.setdefault("request_timeout", 5.0)
    sleeps = []
    exporter = BatchExporter(
        HttpTransport(ingest.endpoint, key),
        ExporterConfig(**options),
        sleep=sleeps.append,
        jitter=lambda: 0.5,
    )
    return exporter, sleeps


def test_http_delivery_sends_authorized_json_to_the_configured_endpoint():
    ingest = FakeIngest()
    exporter, _ = exporter_for(ingest)
    try:
        for index in range(5):
            exporter.emit(span(index))
        diagnostics = exporter.flush(10)
    finally:
        exporter.shutdown(2)
        ingest.close()
    assert diagnostics.acked_spans == 5 and diagnostics.duplicate_spans == 0
    (request,) = ingest.requests
    assert request["path"] == "/v1/ingest"
    headers = {name.lower(): value for name, value in request["headers"].items()}
    assert headers["authorization"] == f"Bearer {KEY}"
    assert headers["content-type"] == "application/json; charset=utf-8"
    assert len(ingest.committed) == 5


def test_lost_reply_retry_reuses_batch_id_and_deduplicates():
    ingest = FakeIngest(script=["lost", "ok"])
    exporter, sleeps = exporter_for(ingest)
    try:
        for index in range(3):
            exporter.emit(span(index))
        diagnostics = exporter.flush(10)
    finally:
        exporter.shutdown(2)
        ingest.close()
    first, second = ingest.requests
    assert first["body"] == second["body"]
    assert len(ingest.committed) == 3
    assert diagnostics.retries == 1 and sleeps == [0.25]
    assert diagnostics.acked_spans == 3 and diagnostics.duplicate_spans == 3


def test_rate_limited_batch_is_retried_with_the_same_content():
    ingest = FakeIngest(script=["429", "ok"])
    exporter, _ = exporter_for(ingest)
    try:
        exporter.emit(span(1))
        diagnostics = exporter.flush(10)
    finally:
        exporter.shutdown(2)
        ingest.close()
    assert [r["mode"] for r in ingest.requests] == ["429", "ok"]
    assert ingest.requests[0]["body"] == ingest.requests[1]["body"]
    assert diagnostics.acked_spans == 1


def test_redirect_is_not_followed_and_credentials_are_not_forwarded():
    ingest = FakeIngest(script=["redirect"])
    exporter, _ = exporter_for(ingest)
    try:
        exporter.emit(span(1))
        diagnostics = exporter.flush(10)
    finally:
        exporter.shutdown(2)
        ingest.close()
    assert len(ingest.requests) == 1
    assert diagnostics.dropped_protocol == 1 and diagnostics.last_error == "redirect"


def test_wrong_key_suspends_export_over_http():
    ingest = FakeIngest()
    exporter, _ = exporter_for(ingest, key="nxt_synthetic1_wrong-secret-value")
    try:
        exporter.emit(span(1))
        diagnostics = exporter.flush(10)
        exporter.emit(span(2))
        later = exporter.diagnostics()
    finally:
        exporter.shutdown(2)
        ingest.close()
    assert diagnostics.suspended and len(ingest.requests) == 1
    assert later.dropped_suspended == 1
    assert "wrong-secret-value" not in repr(later)


# -- caller outcomes under injected failures -------------------------------


def run_workload(wrap):
    """Run sync, async and failing calls. Return outcomes for comparison."""
    outcomes = []

    @wrap
    def leaf(value):
        return value * 2

    @wrap
    def parent(value):
        if value == 3:
            raise ValueError("synthetic failure")
        return leaf(value) + 1

    @wrap
    async def async_parent(value):
        await asyncio.sleep(0)
        return parent(value)

    for value in range(6):
        try:
            outcomes.append(("ok", parent(value)))
        except ValueError as error:
            outcomes.append(("error", type(error).__name__, error.args))
    for value in (1, 3):
        try:
            outcomes.append(("ok", asyncio.run(async_parent(value))))
        except ValueError as error:
            outcomes.append(("error", type(error).__name__, error.args))
    return outcomes


def passthrough(fn):
    return fn


def traced(fn):
    return observe()(fn)


BASELINE = run_workload(passthrough)


def run_with_exporter(exporter):
    init(exporter)
    try:
        assert run_workload(traced) == BASELINE
    finally:
        init()


class InMemorySinkScope:
    def __enter__(self):
        self.sink = InMemorySink()
        init(self.sink)
        return self.sink

    def __exit__(self, *exc):
        init()


def test_baseline_has_both_success_and_failure_outcomes():
    kinds = {outcome[0] for outcome in BASELINE}
    assert kinds == {"ok", "error"}
    with InMemorySinkScope() as sink:
        assert run_workload(traced) == BASELINE
    assert len(sink.spans) > 0


def test_outcomes_match_with_a_full_queue():
    gate = GateTransport()
    exporter, _ = make(gate, max_queue_spans=1, max_batch_age=0.01)
    try:
        run_with_exporter(exporter)
        assert exporter.diagnostics().dropped_queue_full > 0
    finally:
        gate.release.set()
        exporter.shutdown(5)


def test_outcomes_match_with_an_offline_server():
    exporter = BatchExporter(
        HttpTransport(f"http://127.0.0.1:{closed_port()}/v1/ingest", KEY),
        ExporterConfig(max_batch_age=0.05, max_attempts=2, request_timeout=5.0),
        sleep=lambda delay: None,
    )
    try:
        run_with_exporter(exporter)
        diagnostics = exporter.flush(30)
    finally:
        exporter.shutdown(5)
    assert diagnostics.acked_spans == 0 and diagnostics.dropped_retry_exhausted > 0
    assert diagnostics.last_error == "network"


def test_outcomes_match_when_the_server_rate_limits():
    ingest = FakeIngest(default="429")
    exporter, _ = exporter_for(ingest, max_attempts=3)
    try:
        run_with_exporter(exporter)
        diagnostics = exporter.flush(20)
    finally:
        exporter.shutdown(5)
        ingest.close()
    assert diagnostics.acked_spans == 0 and diagnostics.dropped_retry_exhausted > 0
    assert diagnostics.last_error == "rate_limited"


def test_outcomes_match_with_invalid_credentials():
    ingest = FakeIngest()
    exporter, _ = exporter_for(ingest, key="nxt_synthetic1_wrong-secret-value")
    try:
        run_with_exporter(exporter)
        diagnostics = exporter.flush(20)
    finally:
        exporter.shutdown(5)
        ingest.close()
    assert diagnostics.suspended and diagnostics.acked_spans == 0


def test_outcomes_match_when_replies_are_lost():
    ingest = FakeIngest(default="lost")
    exporter, _ = exporter_for(ingest, max_attempts=2)
    try:
        run_with_exporter(exporter)
        diagnostics = exporter.flush(20)
    finally:
        exporter.shutdown(5)
        ingest.close()
    assert diagnostics.acked_spans == 0
    assert diagnostics.dropped_retry_exhausted > 0
    assert len(ingest.committed) > 0


def test_outcomes_match_when_the_transport_misbehaves():
    class Hostile:
        def send(self, body, timeout):
            raise RuntimeError(f"Bearer {KEY}")

    exporter, _ = make(Hostile(), max_attempts=2)
    try:
        run_with_exporter(exporter)
        diagnostics = exporter.flush(20)
    finally:
        exporter.shutdown(5)
    assert diagnostics.acked_spans == 0 and KEY not in repr(diagnostics)


# -- SDK lifecycle ------------------------------------------------------------


def test_sdk_flush_and_shutdown_drive_the_current_exporter():
    transport = RecordingTransport()
    exporter, _ = make(transport, max_batch_age=30.0)
    init(exporter)
    try:

        @observe(kind="tool")
        def operation():
            return 7

        assert operation() == 7
        diagnostics = noinxtrace.flush(10)
        assert diagnostics.acked_spans == 1 and diagnostics.pending_spans == 0
        assert transport.batches()[0]["spans"][0]["name"] == "operation"
        final = noinxtrace.shutdown(10)
        assert final.closed
    finally:
        init()


def test_sdk_flush_without_an_exporter_returns_none():
    init()
    assert noinxtrace.flush(0.1) is None
    assert noinxtrace.shutdown(0.1) is None


def test_invalid_timeouts_are_rejected():
    exporter, _ = make(RecordingTransport())
    for value in (-1, float("nan"), "5", None):
        with pytest.raises(ValueError, match="invalid timeout"):
            exporter.flush(value)
    exporter.shutdown(0)
