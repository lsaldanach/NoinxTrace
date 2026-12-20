"""Bounded background batch exporter for completed spans.

The exporter is a ``Sink``. ``emit`` encodes a span, applies the queue bounds and
returns. One daemon thread forms batches, sends them through a ``Transport`` and
retries transient failures. Failures become counters. They never block or raise
into the observed call. There is no disk spool and no delivery guarantee.
"""

import atexit
import contextlib
import http.client
import io
import ipaddress
import json
import math
import os
import random
import re
import socket
import ssl
import threading
import time
import warnings
import weakref
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlsplit
from uuid import uuid4

from .diagnostics import (
    _TERMINAL_REASONS,
    ExporterDiagnostics,
    _http_failure,
    _warn_loss,
)

SCHEMA_VERSION = 1
DEFAULT_INGEST_PATH = "/v1/ingest"

# The v1 contract caps a request at 1 MiB and decoded text at 512 KiB. Encoded
# JSON is never smaller than the decoded text it carries, so bounding encoded
# bytes below the text cap bounds both.
_MAX_BATCH_BYTES_LIMIT = 500_000
_MAX_BATCH_SPANS_LIMIT = 100
_MAX_ACK_BYTES = 16 * 1024
_LOOPBACK_ADDRESSES = frozenset(
    {ipaddress.IPv4Address("127.0.0.1"), ipaddress.IPv6Address("::1")}
)
_SEND_CHUNK = 64 * 1024
# Pause of the worker after an unexpected crash of one loop iteration. It doubles
# up to the cap and restarts after a good iteration.
_CRASH_PAUSE_MIN = 0.05
_CRASH_PAUSE_MAX = 1.0
_INGEST_KEY = re.compile(r"[\x21-\x7e]{1,256}")
_ADDRESS_CHARS = re.compile(r"[\x00-\x20\x7f]")
_RETRY_AFTER = re.compile(r"[0-9]{1,6}")
_TRANSPORT_ERRORS = frozenset({"timeout", "network", "tls", "transport"})


class TransportError(Exception):
    """A failed delivery attempt. ``kind`` is a short code without secrets."""

    def __init__(self, kind: str = "network") -> None:
        super().__init__(kind)
        self.kind = kind


@dataclass(frozen=True)
class TransportResponse:
    status: int
    body: bytes = b""
    retry_after: str | None = None


class Transport(Protocol):
    def send(self, body: bytes, timeout: float) -> TransportResponse:
        """POST one encoded batch and return the response.

        Raise any exception for a failed attempt. Never follow redirects and
        never include credentials in an exception message.

        A transport may also define ``close()``. ``BatchExporter.shutdown``
        calls it to abort an attempt that is still in flight.
        """


def _is_loopback(host: str) -> bool:
    """True for the literal addresses 127.0.0.1 and ::1, or the name localhost."""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host) in _LOOPBACK_ADDRESSES
    except ValueError:
        return False


class _DeadlineSocket:
    """Socket wrapper that enforces one total deadline over every operation.

    Before each send or receive the remaining time is recomputed and applied to
    the socket, so a peer that answers a few bytes at a time cannot extend an
    attempt past the deadline.
    """

    def __init__(self, sock: socket.socket, deadline: float) -> None:
        self._sock = sock
        self._deadline = deadline

    def _arm(self) -> None:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        self._sock.settimeout(remaining)

    def sendall(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            self._arm()
            view = view[self._sock.send(view[:_SEND_CHUNK]) :]

    def makefile(self, mode: str = "rb", buffering: int | None = None):
        return io.BufferedReader(_DeadlineReader(self))

    def recv_into(self, buffer) -> int:
        self._arm()
        return self._sock.recv_into(buffer)

    def close(self) -> None:
        # http.client closes the connection before it has read the body. The
        # owner closes the real socket once the attempt is over.
        pass


class _DeadlineReader(io.RawIOBase):
    def __init__(self, sock: _DeadlineSocket) -> None:
        self._owner = sock

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        return self._owner.recv_into(buffer)


class HttpTransport:
    """Standard-library HTTP(S) transport for one configured endpoint.

    The default HTTPS context requires TLS 1.2 or newer. A supplied
    ``ssl_context`` must also require TLS 1.2 or newer and verify certificates
    and hostnames, or construction raises ``ValueError``. To trust a private CA,
    use ``ssl.create_default_context(cafile=...)`` and set its
    ``minimum_version`` to ``ssl.TLSVersion.TLSv1_2`` or newer. The transport
    uses the supplied context as-is. Keep its settings fixed while in use.
    Plain HTTP is allowed only for loopback unless ``allow_insecure`` is set.
    """

    def __init__(
        self,
        endpoint: str,
        ingest_key: str,
        *,
        allow_insecure: bool = False,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        if type(ingest_key) is not str or not _INGEST_KEY.fullmatch(ingest_key):
            raise ValueError("invalid ingest key")
        if type(endpoint) is not str or _ADDRESS_CHARS.search(endpoint):
            raise ValueError("invalid endpoint")
        if ssl_context is not None:
            if not isinstance(ssl_context, ssl.SSLContext):
                raise ValueError("invalid ssl context")
            if ssl_context.minimum_version < ssl.TLSVersion.TLSv1_2:
                raise ValueError("ssl_context must require TLS 1.2 or newer")
            if ssl_context.verify_mode == ssl.CERT_NONE:
                raise ValueError("ssl_context must verify certificates")
            if not ssl_context.check_hostname:
                raise ValueError("ssl_context must check hostnames")
        try:
            parts = urlsplit(endpoint)
            port = parts.port
            host = parts.hostname
        except ValueError:
            raise ValueError("invalid endpoint") from None
        scheme = parts.scheme.lower()
        if (
            scheme not in ("http", "https")
            or not host
            or not host.isascii()
            or not parts.path.isascii()
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
            or "?" in endpoint
            or "#" in endpoint
        ):
            raise ValueError("invalid endpoint")
        loopback = _is_loopback(host)
        if scheme == "http" and not loopback:
            if not allow_insecure:
                raise ValueError("https is required for a non-loopback endpoint")
            warnings.warn(
                "HttpTransport sends the ingest key over plain HTTP to a "
                "non-loopback endpoint",
                RuntimeWarning,
                stacklevel=2,
            )
        self._tls = scheme == "https"
        self._host = host
        self._port = port if port is not None else (443 if self._tls else 80)
        self._path = parts.path if parts.path not in ("", "/") else DEFAULT_INGEST_PATH
        self._authorization = f"Bearer {ingest_key}"
        if self._tls and ssl_context is None:
            ssl_context = ssl.create_default_context()
            ssl_context.minimum_version = ssl.TLSVersion.TLSv1_2
        self._context = ssl_context if self._tls else None
        self._active_lock = threading.Lock()
        self._active: socket.socket | None = None

    def _connection(self, timeout: float) -> http.client.HTTPConnection:
        if self._context is not None:
            return http.client.HTTPSConnection(
                self._host, self._port, timeout=timeout, context=self._context
            )
        return http.client.HTTPConnection(self._host, self._port, timeout=timeout)

    def _track(self, sock: socket.socket | None) -> None:
        with self._active_lock:
            self._active = sock

    def _open(self, deadline: float) -> socket.socket:
        """Connect (and handshake) without exceeding the total deadline."""
        error: OSError | None = None
        for family, kind, proto, _, address in socket.getaddrinfo(
            self._host, self._port, type=socket.SOCK_STREAM
        ):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            sock = socket.socket(family, kind, proto)
            self._track(sock)
            try:
                sock.settimeout(remaining)
                sock.connect(address)
            except OSError as failure:
                sock.close()
                error = failure
                continue
            if self._context is None:
                return sock
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                sock.settimeout(remaining)
                wrapped = self._context.wrap_socket(sock, server_hostname=self._host)
            except BaseException:
                sock.close()
                raise
            self._track(wrapped)
            return wrapped
        raise error if error is not None else OSError

    def send(self, body: bytes, timeout: float) -> TransportResponse:
        """POST ``body``. The whole attempt is bounded by ``timeout`` seconds."""
        headers = {
            "Authorization": self._authorization,
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
            "User-Agent": "noinxtrace-python",
            "Connection": "close",
        }
        deadline = time.monotonic() + timeout
        try:
            connection = self._connection(timeout)
        except Exception:  # noqa: BLE001
            raise TransportError("transport") from None
        sock: socket.socket | None = None
        try:
            sock = self._open(deadline)
            connection.sock = _DeadlineSocket(sock, deadline)  # type: ignore[assignment]
            connection.request("POST", self._path, body=body, headers=headers)
            response = connection.getresponse()
            data = response.read(_MAX_ACK_BYTES + 1)
            return TransportResponse(
                response.status, data, response.getheader("Retry-After")
            )
        except TimeoutError:
            raise TransportError("timeout") from None
        except ssl.SSLError:
            raise TransportError("tls") from None
        except (OSError, http.client.HTTPException):
            raise TransportError("network") from None
        except ValueError:  # includes UnicodeError
            raise TransportError("transport") from None
        finally:
            connection.close()
            self._track(None)
            if sock is not None:
                sock.close()

    def close(self) -> None:
        """Abort the connection of an attempt in flight, if there is one."""
        with self._active_lock:
            sock = self._active
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                sock.close()

    def __repr__(self) -> str:
        scheme = "https" if self._tls else "http"
        return f"HttpTransport({scheme}://{self._host}:{self._port})"

    def __reduce__(self):
        raise TypeError("HttpTransport cannot be serialized")


def _check_int(name: str, value: object, minimum: int, maximum: int) -> None:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"invalid exporter config: {name}")


def _check_seconds(name: str, value: object, maximum: float = 3600.0) -> None:
    if (
        type(value) not in (int, float)
        or not math.isfinite(value)
        or not 0 < value <= maximum
    ):
        raise ValueError(f"invalid exporter config: {name}")


@dataclass(frozen=True)
class ExporterConfig:
    """Bounds for queueing, batching, retries and shutdown."""

    max_queue_spans: int = 2048
    max_queue_bytes: int = 4 * 1024 * 1024
    max_span_bytes: int = 128 * 1024
    max_batch_spans: int = _MAX_BATCH_SPANS_LIMIT
    max_batch_bytes: int = 256 * 1024
    max_batch_age: float = 2.0
    request_timeout: float = 5.0
    delivery_deadline: float = 30.0
    max_attempts: int = 4
    backoff_base: float = 0.5
    backoff_cap: float = 8.0
    max_retry_after: float = 30.0
    shutdown_timeout: float = 2.0
    flush_at_exit: bool = True

    def __post_init__(self) -> None:
        _check_int("max_queue_spans", self.max_queue_spans, 1, 1_000_000)
        _check_int("max_queue_bytes", self.max_queue_bytes, 1, 1 << 30)
        _check_int("max_batch_spans", self.max_batch_spans, 1, _MAX_BATCH_SPANS_LIMIT)
        _check_int(
            "max_batch_bytes", self.max_batch_bytes, 1024, _MAX_BATCH_BYTES_LIMIT
        )
        _check_int("max_span_bytes", self.max_span_bytes, 1, self.max_batch_bytes)
        _check_int("max_attempts", self.max_attempts, 1, 20)
        _check_seconds("max_batch_age", self.max_batch_age)
        _check_seconds("request_timeout", self.request_timeout)
        _check_seconds("delivery_deadline", self.delivery_deadline)
        _check_seconds("backoff_base", self.backoff_base)
        _check_seconds("backoff_cap", self.backoff_cap)
        _check_seconds("max_retry_after", self.max_retry_after)
        _check_seconds("shutdown_timeout", self.shutdown_timeout)
        if type(self.flush_at_exit) is not bool:
            raise ValueError("invalid exporter config: flush_at_exit")


_COUNTERS = (
    "received_spans",
    "acked_spans",
    "duplicate_spans",
    "acked_batches",
    "retries",
    "dropped_queue_full",
    "dropped_queue_items",
    "dropped_queue_bytes",
    "dropped_oversized",
    "dropped_invalid",
    "dropped_closed",
    "dropped_suspended",
    "dropped_rejected",
    "dropped_protocol",
    "dropped_retry_exhausted",
    "dropped_shutdown",
    "dropped_fork",
    "dropped_internal",
    "internal_errors",
    *(f"failed_{reason}" for reason in _TERMINAL_REASONS),
)

_live: "weakref.WeakSet[BatchExporter]" = weakref.WeakSet()


def _timeout_arg(timeout: float) -> float:
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout < 0:
        raise ValueError("invalid timeout")
    return min(float(timeout), 3600.0)


def _parse_ack(body: bytes, batch_id: str, count: int) -> tuple[int, int] | None:
    if len(body) > _MAX_ACK_BYTES:
        return None
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return None
    if type(data) is not dict or data.get("batch_id") != batch_id:
        return None
    accepted, duplicates = data.get("accepted"), data.get("duplicates")
    if (
        type(accepted) is not int
        or type(duplicates) is not int
        or accepted < 0
        or duplicates < 0
        or accepted + duplicates != count
    ):
        return None
    return accepted, duplicates


def _error_code(error: BaseException) -> str:
    if isinstance(error, TransportError):
        kind = error.kind
        if type(kind) is str and kind in _TRANSPORT_ERRORS:
            return kind
    if isinstance(error, TimeoutError):
        return "timeout"
    return "transport"


class BatchExporter:
    """A ``Sink`` that exports bounded batches from a background thread.

    Call ``shutdown`` when finished. An exporter that is never shut down keeps
    an idle daemon thread until the process exits.
    """

    def __init__(
        self,
        transport: Transport,
        config: ExporterConfig | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] | None = None,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        self._transport = transport
        self._config = ExporterConfig() if config is None else config
        self._clock = clock
        self._sleep = sleep
        self._jitter = jitter
        self._flush_at_exit = self._config.flush_at_exit
        self._counters = dict.fromkeys(_COUNTERS, 0)
        self._last_error: str | None = None
        self._closed = False
        self._stopping = False
        self._suspended = False
        self._init_runtime_state()
        _live.add(self)

    def _init_runtime_state(self) -> None:
        self._cv = threading.Condition()
        self._queue: deque[tuple[bytes, float]] = deque()
        self._queued_bytes = 0
        self._in_flight = 0
        self._in_flight_bytes = 0
        self._seq_enqueued = 0
        self._seq_done = 0
        self._flush_pending = False
        self._thread: threading.Thread | None = None
        self._pid = os.getpid()

    # -- Sink interface --------------------------------------------------

    def emit(self, span: dict[str, object]) -> None:
        """Queue a completed span. Never blocks on I/O and never raises."""
        try:
            self._accept(span)
        except Exception:  # noqa: BLE001
            with contextlib.suppress(Exception), self._cv:
                self._counters["internal_errors"] += 1

    def _drop(self, reason: str) -> None:
        with self._cv:
            self._counters["received_spans"] += 1
            self._counters[reason] += 1

    def _accept(self, span: dict[str, object]) -> None:
        if self._pid != os.getpid():
            self._reinit_after_fork()
        if self._closed:
            return self._drop("dropped_closed")
        if self._suspended:
            return self._drop("dropped_suspended")
        try:
            raw = json.dumps(
                span, ensure_ascii=False, separators=(",", ":"), allow_nan=False
            ).encode("utf-8")
        except Exception:  # noqa: BLE001
            return self._drop("dropped_invalid")
        size = len(raw)
        if size > self._config.max_span_bytes:
            return self._drop("dropped_oversized")
        with self._cv:
            items_full = (
                len(self._queue) + self._in_flight >= self._config.max_queue_spans
            )
            bytes_full = (
                self._queued_bytes + self._in_flight_bytes + size
                > self._config.max_queue_bytes
            )
            self._counters["received_spans"] += 1
            if self._closed:
                self._counters["dropped_closed"] += 1
            elif self._suspended:
                self._counters["dropped_suspended"] += 1
            elif items_full or bytes_full:
                self._counters["dropped_queue_full"] += 1
                self._counters["dropped_queue_items"] += int(items_full)
                self._counters["dropped_queue_bytes"] += int(bytes_full)
                _warn_loss("queue_full", 1)
            elif not self._ensure_thread_locked():
                self._counters["dropped_closed"] += 1
            else:
                self._queue.append((raw, self._clock()))
                self._queued_bytes += size
                self._seq_enqueued += 1
                if (
                    len(self._queue) == 1
                    or len(self._queue) >= self._config.max_batch_spans
                    or self._queued_bytes >= self._config.max_batch_bytes
                ):
                    self._cv.notify_all()

    def _ensure_thread_locked(self) -> bool:
        thread = self._thread
        if thread is not None and thread.is_alive():
            return True
        thread = threading.Thread(
            target=self._run, name="noinxtrace-exporter", daemon=True
        )
        try:
            thread.start()
        except RuntimeError:
            return False
        self._thread = thread
        return True

    # -- Lifecycle -------------------------------------------------------

    def flush(self, timeout: float = 5.0) -> ExporterDiagnostics:
        """Send spans received so far, waiting at most ``timeout`` seconds."""
        wait = _timeout_arg(timeout)
        if self._pid != os.getpid():
            self._reinit_after_fork()
        with self._cv:
            target = self._seq_enqueued
            if self._seq_done < target:
                if self._queue and not self._ensure_thread_locked():
                    self._abandon_queue_locked("dropped_closed")
                else:
                    self._flush_pending = True
                    self._cv.notify_all()
                    self._cv.wait_for(lambda: self._seq_done >= target, timeout=wait)
            return self._snapshot_locked()

    def shutdown(self, timeout: float = 5.0) -> ExporterDiagnostics:
        """Stop accepting spans, try to drain within ``timeout``, then stop."""
        wait = _timeout_arg(timeout)
        started = time.monotonic()
        if self._pid != os.getpid():
            self._reinit_after_fork()
        with self._cv:
            self._closed = True
            target = self._seq_enqueued
            if self._seq_done < target:
                if self._queue and not self._ensure_thread_locked():
                    self._abandon_queue_locked("dropped_closed")
                else:
                    self._flush_pending = True
                    self._cv.notify_all()
                    self._cv.wait_for(lambda: self._seq_done >= target, timeout=wait)
            self._stopping = True
            self._abandon_queue_locked("dropped_shutdown")
            self._cv.notify_all()
            thread = self._thread
        # Abort an attempt that outlived the drain so the worker can stop.
        close = getattr(self._transport, "close", None)
        if callable(close):
            with contextlib.suppress(Exception):
                close()
        if thread is not None and thread is not threading.current_thread():
            thread.join(max(0.0, wait - (time.monotonic() - started)))
        return self.diagnostics()

    def diagnostics(self) -> ExporterDiagnostics:
        with self._cv:
            return self._snapshot_locked()

    def _abandon_queue_locked(self, reason: str) -> None:
        count = len(self._queue)
        if count:
            self._counters[reason] += count
            self._seq_done += count
            self._queue.clear()
            self._queued_bytes = 0
            self._cv.notify_all()

    def _snapshot_locked(self) -> ExporterDiagnostics:
        counters = self._counters
        return ExporterDiagnostics(
            pending_spans=len(self._queue) + self._in_flight,
            pending_bytes=self._queued_bytes + self._in_flight_bytes,
            suspended=self._suspended,
            closed=self._closed,
            last_error=self._last_error,
            **counters,
        )

    def _reinit_after_fork(self) -> None:
        """Give a forked child fresh locks and no inherited work or thread."""
        inherited = len(self._queue) + self._in_flight
        self._init_runtime_state()
        self._counters["dropped_fork"] += inherited

    def __repr__(self) -> str:
        return f"BatchExporter(closed={self._closed}, suspended={self._suspended})"

    # -- Worker ----------------------------------------------------------

    def _run(self) -> None:
        pause = _CRASH_PAUSE_MIN
        while True:
            try:
                items = self._next_batch()
                if items is None:
                    return
                self._deliver(items)
                pause = _CRASH_PAUSE_MIN
            except BaseException:  # noqa: BLE001
                with self._cv:
                    self._counters["internal_errors"] += 1
                    self._counters["dropped_internal"] += self._in_flight
                    self._counters["failed_internal"] += self._in_flight
                    if self._in_flight:
                        _warn_loss("internal", self._in_flight)
                    self._seq_done += self._in_flight
                    self._in_flight = 0
                    self._in_flight_bytes = 0
                    self._cv.notify_all()
                    if self._stopping:
                        return
                    # A persistent failure must not spin. Waiting on the
                    # condition keeps shutdown prompt.
                    self._cv.wait_for(lambda: self._stopping, timeout=pause)
                    if self._stopping:
                        return
                pause = min(pause * 2, _CRASH_PAUSE_MAX)

    def _next_batch(self) -> list[bytes] | None:
        config = self._config
        with self._cv:
            while True:
                if self._stopping:
                    return None
                timeout = None
                if self._queue:
                    age = self._clock() - self._queue[0][1]
                    if (
                        self._flush_pending
                        or age >= config.max_batch_age
                        or len(self._queue) >= config.max_batch_spans
                        or self._queued_bytes >= config.max_batch_bytes
                    ):
                        return self._pop_batch_locked()
                    timeout = max(config.max_batch_age - age, 0.001)
                else:
                    self._flush_pending = False
                self._cv.wait(timeout)

    def _pop_batch_locked(self) -> list[bytes]:
        config = self._config
        items: list[bytes] = []
        total = 0
        while self._queue and len(items) < config.max_batch_spans:
            size = len(self._queue[0][0])
            if items and total + size > config.max_batch_bytes:
                break
            items.append(self._queue.popleft()[0])
            total += size
        self._queued_bytes -= total
        self._in_flight = len(items)
        self._in_flight_bytes = total
        return items

    def _finish(
        self, count: int, counter: str, reason: str, request_id: str = "-"
    ) -> None:
        with self._cv:
            self._counters[counter] += count
            self._counters[f"failed_{reason}"] += count
            self._in_flight = 0
            self._in_flight_bytes = 0
            self._seq_done += count
            _warn_loss(reason, count, request_id)
            self._cv.notify_all()

    def _deliver(self, items: list[bytes]) -> None:
        config = self._config
        count = len(items)
        batch_id = str(uuid4())
        body = (
            (
                f'{{"schema_version":{SCHEMA_VERSION},"batch_id":"{batch_id}","spans":['
            ).encode()
            + b",".join(items)
            + b"]}"
        )
        deadline = self._clock() + config.delivery_deadline
        attempt = 0
        reason, request_id = "timeout", "-"
        while True:
            attempt += 1
            if self._stopping:
                return self._finish(count, "dropped_shutdown", "shutdown")
            remaining = deadline - self._clock()
            if remaining <= 0:
                return self._finish(
                    count, "dropped_retry_exhausted", reason, request_id
                )
            verdict, reason, request_id, retry_after = self._attempt(
                body, batch_id, count, min(config.request_timeout, remaining)
            )
            if verdict == "acked":
                return
            if verdict == "rejected":
                return self._finish(count, "dropped_rejected", reason, request_id)
            if verdict == "protocol":
                return self._finish(count, "dropped_protocol", reason, request_id)
            if verdict == "suspend":
                with self._cv:
                    self._suspended = True
                    self._abandon_queue_locked("dropped_suspended")
                return self._finish(count, "dropped_rejected", reason, request_id)
            if attempt >= config.max_attempts:
                return self._finish(
                    count, "dropped_retry_exhausted", reason, request_id
                )
            ceiling = min(config.backoff_cap, config.backoff_base * 2 ** (attempt - 1))
            delay = min(max(self._jitter(), 0.0), 1.0) * ceiling
            if retry_after is not None:
                delay = max(delay, min(retry_after, config.max_retry_after))
            if self._clock() + delay >= deadline:
                return self._finish(
                    count, "dropped_retry_exhausted", reason, request_id
                )
            with self._cv:
                self._counters["retries"] += 1
            if not self._pause(delay):
                return self._finish(count, "dropped_shutdown", "shutdown")

    def _pause(self, delay: float) -> bool:
        if self._sleep is not None:
            self._sleep(delay)
            return not self._stopping
        with self._cv:
            self._cv.wait_for(lambda: self._stopping, timeout=delay)
            return not self._stopping

    def _note(self, code: str) -> None:
        with self._cv:
            self._last_error = code

    def _attempt(
        self, body: bytes, batch_id: str, count: int, timeout: float
    ) -> tuple[str, str, str, float | None]:
        try:
            response = self._transport.send(body, timeout)
            status = response.status
            payload = response.body
            retry_after = response.retry_after
            if type(status) is not int or type(payload) is not bytes:
                raise TypeError
        except Exception as error:  # noqa: BLE001
            code = _error_code(error)
            self._note(code)
            return "retry", code, "-", None
        if status == 200:
            ack = _parse_ack(payload, batch_id, count)
            if ack is None:
                self._note("protocol")
                return "protocol", "protocol", "-", None
            with self._cv:
                self._counters["acked_spans"] += count
                self._counters["duplicate_spans"] += ack[1]
                self._counters["acked_batches"] += 1
                self._in_flight = 0
                self._in_flight_bytes = 0
                self._seq_done += count
                self._cv.notify_all()
            return "acked", "", "-", None
        reason, request_id = _http_failure(status, payload, _MAX_ACK_BYTES)
        if status in (401, 403):
            self._note("unauthenticated")
            return "suspend", reason, request_id, None
        if status == 429 or 500 <= status <= 599:
            self._note("rate_limited" if status == 429 else "server_error")
            seconds = None
            if isinstance(retry_after, str) and _RETRY_AFTER.fullmatch(
                retry_after.strip()
            ):
                seconds = float(retry_after.strip())
            return "retry", reason, request_id, seconds
        if 300 <= status <= 399:
            self._note("redirect")
            return "protocol", "protocol", "-", None
        if 400 <= status <= 499:
            self._note("rejected")
            return "rejected", reason, request_id, None
        self._note("protocol")
        return "protocol", "protocol", "-", None


def _after_fork_in_child() -> None:
    for exporter in list(_live):
        exporter._reinit_after_fork()


def _flush_at_exit() -> None:
    for exporter in list(_live):
        if exporter._flush_at_exit:
            with contextlib.suppress(Exception):
                exporter.shutdown(exporter._config.shutdown_timeout)


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_in_child)
atexit.register(_flush_at_exit)
