"""Process-local operational measurements with a fixed Prometheus series set."""

from http.server import BaseHTTPRequestHandler
from ipaddress import ip_address
from socket import AF_INET6
from socketserver import TCPServer, ThreadingMixIn
from threading import BoundedSemaphore, Lock, Thread
from time import perf_counter

from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.pool import AsyncAdaptedQueuePool

PROMETHEUS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

# docs/CONTRACTS.md, "Atomic batch outcomes". Unknown codes never create a series.
_INGEST_CODES = (
    "malformed_json",
    "unauthenticated",
    "forbidden",
    "span_conflict",
    "payload_too_large",
    "unsupported_media_type",
    "unsupported_schema_version",
    "invalid_batch",
    "rate_limited",
    "temporarily_unavailable",
)


class Duration:
    def __init__(self) -> None:
        self._lock = Lock()
        self._count = 0
        self._seconds = 0.0

    def observe(self, seconds: float) -> None:
        with self._lock:
            self._count += 1
            self._seconds += seconds

    def exposition(self, name: str) -> str:
        with self._lock:
            return (
                f"# TYPE {name} summary\n"
                f"{name}_count {self._count}\n"
                f"{name}_sum {self._seconds}\n"
            )


class MetricsPool(AsyncAdaptedQueuePool):
    """Time checkout attempts, including connection setup and pool timeouts."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.wait = Duration()

    def connect(self):
        started = perf_counter()
        try:
            return super().connect()
        finally:
            self.wait.observe(perf_counter() - started)


class Metrics:
    def __init__(self, engine: AsyncEngine | None = None) -> None:
        self._engine = engine
        self._lock = Lock()
        self._accepted = 0
        self._duplicates = 0
        self._discarded = 0
        self._rejections = dict.fromkeys(_INGEST_CODES, 0)
        self.request_duration = Duration()

    def committed(self, acknowledgement: dict[str, str | int]) -> None:
        with self._lock:
            self._accepted += int(acknowledgement["accepted"])
            self._duplicates += int(acknowledgement["duplicates"])

    def discarded(self, spans: int) -> None:
        """Spans acknowledged but not stored because of deletion or expiry."""
        with self._lock:
            self._discarded += spans

    def rejected(self, code: str) -> None:
        with self._lock:
            if code in self._rejections:
                self._rejections[code] += 1

    def exposition(self) -> bytes:
        spans = "noinxtrace_ingest_spans_total"
        rejections = "noinxtrace_ingest_rejected_requests_total"
        discarded = "noinxtrace_ingest_discarded_spans_total"
        with self._lock:
            lines = [
                f"# TYPE {spans} counter\n",
                f'{spans}{{result="accepted"}} {self._accepted}\n',
                f'{spans}{{result="duplicate"}} {self._duplicates}\n',
                f"# TYPE {discarded} counter\n",
                f"{discarded} {self._discarded}\n",
                f"# TYPE {rejections} counter\n",
                *(
                    f'{rejections}{{code="{code}"}} {self._rejections[code]}\n'
                    for code in _INGEST_CODES
                ),
            ]
        lines.append(
            self.request_duration.exposition("noinxtrace_request_duration_seconds")
        )
        pool = getattr(self._engine, "pool", None)
        if isinstance(pool, MetricsPool):
            lines.append(pool.wait.exposition("noinxtrace_db_pool_wait_seconds"))
            in_use = "noinxtrace_db_pool_in_use_connections"
            lines.append(f"# TYPE {in_use} gauge\n{in_use} {pool.checkedout()}\n")
        return "".join(lines).encode("ascii")


class _ScrapeHandler(BaseHTTPRequestHandler):
    timeout = 2

    def do_GET(self) -> None:
        if (
            self.path != "/metrics"
            or self.headers.get_all("Host") != [self.server.scrape_host]
            or "Origin" in self.headers
        ):
            self.send_error(404)
            return
        payload = self.server.metrics.exposition()
        self.send_response_only(200)
        self.send_header("Content-Type", PROMETHEUS_CONTENT_TYPE)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(payload)

    def send_error(self, code, message=None, explain=None) -> None:
        # The standard error page can quote the request line or method.
        self.send_response_only(code)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format, *args) -> None:
        pass


class MetricsListener(ThreadingMixIn, TCPServer):
    """A separate, bounded listener with no API routes or request logging."""

    daemon_threads = True

    def __init__(self, address: tuple[str, int], metrics: Metrics) -> None:
        host, _ = address
        self.metrics = metrics
        self._slots = BoundedSemaphore(4)
        # HTTPServer defaults to IPv4 even for a numeric IPv6 literal.
        if ip_address(host).version == 6:
            self.address_family = AF_INET6
        super().__init__(address, _ScrapeHandler)
        rendered = f"[{host}]" if ":" in host else host
        self.scrape_host = f"{rendered}:{self.server_address[1]}"

    def process_request(self, request, client_address) -> None:
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request, client_address) -> None:
        pass

    def start(self) -> None:
        Thread(
            target=self.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True
        ).start()

    def stop(self) -> None:
        self.shutdown()
        self.server_close()
