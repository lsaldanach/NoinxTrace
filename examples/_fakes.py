"""Offline doubles shared by the examples. Synthetic data only, no network."""

import json
import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace

from noinxtrace.exporter import TransportError, TransportResponse

# A secret-looking value that the SDK masks before export. It is not a credential.
PRIVATE_MARKER = "synthetic-private-marker"


class NetworkAttempt(RuntimeError):
    """An example tried to open a network connection."""


_allow_socketpair = threading.local()


@contextmanager
def offline_guard() -> Iterator[None]:
    """Fail any attempt to resolve a name or open a connection inside the block.

    Python on Windows builds an event loop's internal pipe from a loopback
    connection made by ``socket.socketpair``. That call is the one exception.
    """
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_socketpair = socket.socketpair
    # Name lookups, connection helpers and datagram sends are refused outright.
    refused_module_calls = (
        "create_connection",
        "getaddrinfo",
        "gethostbyname",
        "gethostbyname_ex",
        "getnameinfo",
    )
    # ``sendmsg`` does not exist on every platform, so patch only what is there.
    refused_socket_calls = tuple(
        name for name in ("sendto", "sendmsg") if hasattr(socket.socket, name)
    )
    saved_module = {name: getattr(socket, name) for name in refused_module_calls}
    saved_socket = {name: getattr(socket.socket, name) for name in refused_socket_calls}

    def refuse(*_args, **_kwargs):
        raise NetworkAttempt("an example attempted a network connection")

    def connect(self, address, *args, **kwargs):
        if getattr(_allow_socketpair, "active", False):
            return real_connect(self, address, *args, **kwargs)
        return refuse()

    def connect_ex(self, address, *args, **kwargs):
        if getattr(_allow_socketpair, "active", False):
            return real_connect_ex(self, address, *args, **kwargs)
        return refuse()

    def socketpair(*args, **kwargs):
        _allow_socketpair.active = True
        try:
            return real_socketpair(*args, **kwargs)
        finally:
            _allow_socketpair.active = False

    socket.socket.connect = connect
    socket.socket.connect_ex = connect_ex
    socket.socketpair = socketpair
    for name in refused_module_calls:
        setattr(socket, name, refuse)
    for name in refused_socket_calls:
        setattr(socket.socket, name, refuse)
    try:
        yield
    finally:
        socket.socket.connect = real_connect
        socket.socket.connect_ex = real_connect_ex
        socket.socketpair = real_socketpair
        for name, original in saved_module.items():
            setattr(socket, name, original)
        for name, original in saved_socket.items():
            setattr(socket.socket, name, original)


class FakeTransport:
    """An in-process transport that acknowledges batches and keeps their spans.

    ``fail_first`` answers that many attempts with HTTP 503 to show a retry.
    ``error_first`` raises a network error for that many attempts before that.
    """

    def __init__(self, *, fail_first: int = 0, error_first: int = 0) -> None:
        self._lock = threading.Lock()
        self._errors = error_first
        self._failures = fail_first
        self.attempts = 0
        self.spans: list[dict] = []
        self._seen: set[str] = set()

    def send(self, body: bytes, timeout: float) -> TransportResponse:
        with self._lock:
            self.attempts += 1
            if self._errors > 0:
                self._errors -= 1
                raise TransportError("network")
            if self._failures > 0:
                self._failures -= 1
                return TransportResponse(503, b'{"code":"temporarily_unavailable"}')
            batch = json.loads(body)
            new = [span for span in batch["spans"] if span["span_id"] not in self._seen]
            self._seen.update(span["span_id"] for span in new)
            self.spans.extend(new)
            ack = {
                "batch_id": batch["batch_id"],
                "accepted": len(new),
                "duplicates": len(batch["spans"]) - len(new),
            }
        return TransportResponse(200, json.dumps(ack).encode())

    def close(self) -> None:
        pass


def chat_response(content: str, usage: tuple[int, int] | None = None):
    """Return an object shaped like an OpenAI chat completion. ``usage`` may be None."""
    reported = None
    if usage is not None:
        reported = SimpleNamespace(prompt_tokens=usage[0], completion_tokens=usage[1])
    message = SimpleNamespace(role="assistant", content=content)
    return SimpleNamespace(
        model="fake-chat-model",
        usage=reported,
        choices=[SimpleNamespace(message=message)],
    )


def fake_openai(*replies):
    """A client double whose ``chat.completions.create`` returns each reply once."""
    queue = list(replies)

    def create(*, model, messages):
        return queue.pop(0)

    return SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )


def capture_state(envelope: dict | None) -> str:
    """Name what a span says about captured text: omitted, masked or captured."""
    if envelope is None or envelope.get("state") == "omitted":
        return "omitted"
    if envelope["state"] == "masked":
        return "masked"
    text = json.dumps(envelope.get("value"))
    return "masked" if "[masked]" in text else envelope["state"]


def trace_ids(spans: list[dict]) -> list[str]:
    """Distinct trace IDs in first-seen order."""
    return list(dict.fromkeys(span["trace_id"] for span in spans))
