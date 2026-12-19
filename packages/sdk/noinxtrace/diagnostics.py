"""Local, content-free diagnostics for SDK capture and delivery."""

import json
import logging
import os
import re
from contextlib import suppress
from contextvars import Context
from dataclasses import dataclass, replace
from threading import Condition, Lock, Thread
from time import monotonic

_HTTP_FAILURES = {
    400: "malformed_json",
    401: "unauthenticated",
    403: "forbidden",
    409: "span_conflict",
    413: "payload_too_large",
    415: "unsupported_media_type",
    422: "invalid_batch",
    429: "rate_limited",
    503: "temporarily_unavailable",
}
_TERMINAL_REASONS = (
    *_HTTP_FAILURES.values(),
    "unsupported_schema_version",
    "rejected",
    "server_error",
    "protocol",
    "timeout",
    "network",
    "tls",
    "transport",
    "shutdown",
    "internal",
)
_REQUEST_ID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)
_WARNING_INTERVAL = 60.0
_logger = logging.getLogger("noinxtrace")
_logger.addHandler(logging.NullHandler())


@dataclass(frozen=True)
class ExporterDiagnostics:
    """Aggregate counts. Carries no span content, endpoint or credentials.

    ``received_spans`` equals ``pending_spans + acked_spans + dropped_spans``.
    The additional breakdowns and pre-export drops do not change that total.
    """

    received_spans: int = 0
    pending_spans: int = 0
    pending_bytes: int = 0
    acked_spans: int = 0
    duplicate_spans: int = 0
    acked_batches: int = 0
    retries: int = 0
    dropped_queue_full: int = 0
    dropped_oversized: int = 0
    dropped_invalid: int = 0
    dropped_closed: int = 0
    dropped_suspended: int = 0
    dropped_rejected: int = 0
    dropped_protocol: int = 0
    dropped_retry_exhausted: int = 0
    dropped_shutdown: int = 0
    dropped_fork: int = 0
    dropped_internal: int = 0
    internal_errors: int = 0
    suspended: bool = False
    closed: bool = False
    last_error: str | None = None
    dropped_queue_items: int = 0
    dropped_queue_bytes: int = 0
    dropped_sanitizer: int = 0
    dropped_no_scope: int = 0
    failed_malformed_json: int = 0
    failed_unauthenticated: int = 0
    failed_forbidden: int = 0
    failed_span_conflict: int = 0
    failed_payload_too_large: int = 0
    failed_unsupported_media_type: int = 0
    failed_invalid_batch: int = 0
    failed_unsupported_schema_version: int = 0
    failed_rate_limited: int = 0
    failed_temporarily_unavailable: int = 0
    failed_rejected: int = 0
    failed_server_error: int = 0
    failed_protocol: int = 0
    failed_timeout: int = 0
    failed_network: int = 0
    failed_tls: int = 0
    failed_transport: int = 0
    failed_shutdown: int = 0
    failed_internal: int = 0

    @property
    def dropped_spans(self) -> int:
        return (
            self.dropped_queue_full
            + self.dropped_oversized
            + self.dropped_invalid
            + self.dropped_closed
            + self.dropped_suspended
            + self.dropped_rejected
            + self.dropped_protocol
            + self.dropped_retry_exhausted
            + self.dropped_shutdown
            + self.dropped_fork
            + self.dropped_internal
        )


def _http_failure(status: int, body: bytes, body_limit: int) -> tuple[str, str]:
    """Classify from HTTP status and trusted contract literals only."""
    reason = _HTTP_FAILURES.get(status)
    if reason is None:
        return ("server_error" if status >= 500 else "rejected"), "-"
    if len(body) > body_limit:
        return reason, "-"
    try:
        data = json.loads(body.decode("utf-8"))
    except (ValueError, RecursionError):
        return reason, "-"
    if type(data) is not dict:
        return reason, "-"
    code = data.get("code")
    if status == 422 and code == "unsupported_schema_version":
        reason = "unsupported_schema_version"
    request_id = data.get("request_id")
    if code == reason and type(request_id) is str and _REQUEST_ID.fullmatch(request_id):
        return reason, request_id
    return reason, "-"


class _WarningDispatcher:
    """Bounded handoff to logging handlers, which may perform their own I/O."""

    def __init__(self) -> None:
        self.enabled = False
        self._cv = Condition()
        self._worker: Thread | None = None
        self._pending: dict[str, tuple[int, str]] = {}
        self._next_warning: dict[str, float] = {}

    def configure(self, enabled: bool) -> None:
        with self._cv:
            if enabled and self._worker is None:
                worker = Thread(
                    target=Context().run,
                    args=(self._run,),
                    name="noinxtrace-warnings",
                    daemon=True,
                )
                worker.start()
                self._worker = worker
            self.enabled = enabled
            if not enabled:
                self._pending.clear()

    def submit(self, reason: str, count: int, request_id: str) -> None:
        with self._cv:
            if (
                self.enabled
                and reason not in self._pending
                and monotonic() >= self._next_warning.get(reason, float("-inf"))
            ):
                self._pending[reason] = (count, request_id)
                self._cv.notify()

    def _run(self) -> None:
        while True:
            with self._cv:
                self._cv.wait_for(lambda: bool(self._pending))
                reason = next(iter(self._pending))
                count, request_id = self._pending.pop(reason)
                self._next_warning[reason] = monotonic() + _WARNING_INTERVAL
            with suppress(Exception):
                _logger.warning(
                    "reason=%s count=%d request_id=%s", reason, count, request_id
                )


_warnings = _WarningDispatcher()
_capture_lock = Lock()
_capture_counts = {"sanitizer": 0, "no_scope": 0}


def configure_warnings(enabled: bool = True) -> None:
    """Opt in to rate-limited warnings on the ``noinxtrace`` logger."""
    _warnings.configure(enabled)


def _warn_loss(reason: str, count: int, request_id: str = "-") -> None:
    if _warnings.enabled:
        with suppress(Exception):
            _warnings.submit(reason, count, request_id)


def _record_capture_loss(reason: str) -> None:
    with _capture_lock:
        _capture_counts[reason] += 1
    _warn_loss(reason, 1)


def _with_capture_counts(snapshot: ExporterDiagnostics) -> ExporterDiagnostics:
    with _capture_lock:
        sanitizer = _capture_counts["sanitizer"]
        no_scope = _capture_counts["no_scope"]
    return replace(snapshot, dropped_sanitizer=sanitizer, dropped_no_scope=no_scope)


def diagnostics() -> ExporterDiagnostics:
    """Return counters for the active exporter and process-local capture losses."""
    from .context import _current_sink, _delivery_diagnostics

    return _with_capture_counts(_delivery_diagnostics(_current_sink()))


def _after_fork_in_child() -> None:
    global _capture_lock, _capture_counts, _warnings
    _capture_lock = Lock()
    _capture_counts = {"sanitizer": 0, "no_scope": 0}
    _warnings = _WarningDispatcher()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_in_child)
