"""A loopback provider that answers in each real wire format."""

import json
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

import noinxtrace
from noinxtrace.sink import InMemorySink

# Appears in every prompt and every reply. Default capture must never export it.
CANARY = "amber-orchid-canary"


class _Provider(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self.server_port}"
        self.requests = []
        self._reply = (500, "text/plain", b"no reply was configured")

    def json(self, body, status=200):
        self._reply = (status, "application/json", json.dumps(body).encode())

    def events(self, events, *, done=False):
        """Server-sent events. A tuple names the event, a dict is data only."""
        text = ""
        for event in events:
            if isinstance(event, tuple):
                text += f"event: {event[0]}\n"
                event = event[1]
            text += f"data: {json.dumps(event)}\n\n"
        if done:
            text += "data: [DONE]\n\n"
        self._reply = (200, "text/event-stream", text.encode())

    def lines(self, records):
        body = "".join(json.dumps(record) + "\n" for record in records)
        self._reply = (200, "application/x-ndjson", body.encode())


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        self.server.requests.append((self.path, json.loads(self.rfile.read(length))))
        status, content_type, body = self.server._reply
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def provider(monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    resolve = socket.getaddrinfo

    def loopback_only(host, *args, **kwargs):
        if host not in ("127.0.0.1", b"127.0.0.1"):
            pytest.fail("A provider fixture attempted to leave loopback")
        return resolve(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", loopback_only)
    server = _Provider()
    thread = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join(5)


@pytest.fixture
def spans():
    sink = InMemorySink()
    noinxtrace.init(sink)
    yield lambda: sink.spans
    noinxtrace.init()


@pytest.fixture
def one_span(spans):
    """Return the only span, after checking the fields every model call shares."""

    def check(name, status="success", usage=None, model=None):
        (span,) = spans()
        assert (span["name"], span["kind"], span["status"]) == (name, "model", status)
        assert span.get("model") == model
        counts = span.get("usage", {})
        reported = (counts.get("input_tokens"), counts.get("output_tokens"))
        assert reported == (usage or (None, None))
        assert span["provider"] == name.split(".")[0]
        assert "input" not in span and "output" not in span
        assert CANARY not in json.dumps(span)
        return span

    return check
