"""Exporter setup from environment variables. No test opens a connection."""

import json
import os

import pytest

import noinxtrace
from noinxtrace import environment
from noinxtrace.context import _current_sink
from noinxtrace.exporter import HttpTransport, TransportResponse
from noinxtrace.sink import InMemorySink

KEY = "_".join(("nxt", "a" * 32, "b" * 64))
OTHER_KEY = "_".join(("nxt", "c" * 32, "d" * 64))
ENDPOINT = "http://127.0.0.1:8000/v1/ingest"


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for name in ("ENDPOINT", "INGEST_KEY", "INGEST_KEY_FILE"):
        monkeypatch.delenv("NOINXTRACE_" + name, raising=False)
    monkeypatch.setattr(environment, "_installed", None)
    default = noinxtrace.init()
    yield default
    sink = _current_sink()
    if isinstance(sink, noinxtrace.BatchExporter):
        sink.shutdown(timeout=1)
    noinxtrace.init()


@pytest.fixture
def sent(monkeypatch):
    requests = []

    def send(transport, body, timeout):
        batch = json.loads(body)
        requests.append((transport, batch["spans"]))
        ack = {
            "batch_id": batch["batch_id"],
            "accepted": len(batch["spans"]),
            "duplicates": 0,
        }
        return TransportResponse(200, json.dumps(ack).encode())

    monkeypatch.setattr(HttpTransport, "send", send)
    return requests


def _key_file(tmp_path, content):
    path = tmp_path / "ingest.key"
    path.write_bytes(content)
    return str(path)


def _rejected(*secrets):
    with pytest.raises(ValueError) as caught:
        noinxtrace.init_from_env()
    error = caught.value
    message = f"{error} {error!r}"
    assert not any(secret in message for secret in secrets)
    # Nothing that could hold the content is chained into a traceback.
    assert error.__cause__ is None
    assert error.__context__ is None or error.__suppress_context__
    return str(error)


@pytest.mark.parametrize("values", [{}, {"INGEST_KEY": "", "INGEST_KEY_FILE": ""}])
def test_without_a_key_the_sink_is_left_alone(monkeypatch, clean, values):
    for name, value in values.items():
        monkeypatch.setenv("NOINXTRACE_" + name, value)
    # An endpoint alone does not turn export on, and it is not validated.
    monkeypatch.setenv("NOINXTRACE_ENDPOINT", "not a url")

    assert noinxtrace.init_from_env() is False
    assert _current_sink() is clean
    assert isinstance(clean, InMemorySink)


@pytest.mark.parametrize("source", ["variable", "file"])
def test_a_key_installs_the_exporter(monkeypatch, tmp_path, sent, source):
    if source == "variable":
        monkeypatch.setenv("NOINXTRACE_INGEST_KEY", f" {KEY}\n")
    else:
        path = _key_file(tmp_path, f"\n {KEY} \r\n".encode())
        monkeypatch.setenv("NOINXTRACE_INGEST_KEY_FILE", path)

    assert noinxtrace.init_from_env() is True

    @noinxtrace.observe()
    def work():
        return 1

    work()
    assert noinxtrace.flush(timeout=5).acked_spans == 1
    transport = sent[0][0]
    assert transport._authorization == f"Bearer {KEY}"
    assert (transport._host, transport._port, transport._path) == (
        "127.0.0.1",
        8000,
        "/v1/ingest",
    )


def test_endpoint_override(monkeypatch):
    monkeypatch.setenv("NOINXTRACE_INGEST_KEY", KEY)
    monkeypatch.setenv("NOINXTRACE_ENDPOINT", "https://ingest.example.test/custom")

    assert noinxtrace.init_from_env() is True
    transport = _current_sink()._transport
    assert (transport._tls, transport._host, transport._path) == (
        True,
        "ingest.example.test",
        "/custom",
    )


def test_both_key_variables_are_an_error(monkeypatch, tmp_path, clean):
    path = _key_file(tmp_path, OTHER_KEY.encode())
    monkeypatch.setenv("NOINXTRACE_INGEST_KEY", KEY)
    monkeypatch.setenv("NOINXTRACE_INGEST_KEY_FILE", path)

    assert "only one of" in _rejected(KEY, OTHER_KEY)
    assert _current_sink() is clean


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"  \n",
        f"{KEY} {OTHER_KEY}".encode(),
        f"{KEY}\n{OTHER_KEY}\n".encode(),
        KEY.encode() + b"\xff",
        KEY.encode("utf-16"),
        KEY.encode() + b" " * 1024,
    ],
    ids=["empty", "blank", "space", "lines", "non-ascii", "utf-16", "too-large"],
)
def test_a_bad_key_file_is_rejected(monkeypatch, tmp_path, clean, content):
    path = _key_file(tmp_path, content)
    monkeypatch.setenv("NOINXTRACE_INGEST_KEY_FILE", path)

    _rejected(KEY, "a" * 32)
    assert _current_sink() is clean


@pytest.mark.parametrize("kind", ["missing", "directory", "device", "fifo"])
def test_only_a_readable_regular_file_is_accepted(monkeypatch, tmp_path, kind):
    if kind == "missing":
        # A key pasted into the path variable must not be echoed.
        path = KEY
    elif kind == "directory":
        path = str(tmp_path)
    elif kind == "device":
        path = os.devnull
    else:
        if not hasattr(os, "mkfifo"):
            pytest.skip("no FIFOs on this platform")
        path = str(tmp_path / "pipe")
        os.mkfifo(path)
    monkeypatch.setenv("NOINXTRACE_INGEST_KEY_FILE", path)

    assert "cannot be read" in _rejected(KEY, path)


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_a_world_readable_secret_is_accepted(monkeypatch, tmp_path):
    path = _key_file(tmp_path, KEY.encode())
    os.chmod(path, 0o444)
    monkeypatch.setenv("NOINXTRACE_INGEST_KEY_FILE", path)

    assert noinxtrace.init_from_env() is True


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://ingest.example.test/v1/ingest",
        "ftp://127.0.0.1/v1/ingest",
        f"https://user:{OTHER_KEY}@ingest.example.test/v1/ingest",
        "https://ingest.example.test/v1/ingest?a=1",
        " http://127.0.0.1:8000/v1/ingest",
    ],
)
def test_an_invalid_endpoint_is_rejected(monkeypatch, clean, endpoint):
    monkeypatch.setenv("NOINXTRACE_INGEST_KEY", KEY)
    monkeypatch.setenv("NOINXTRACE_ENDPOINT", endpoint)

    _rejected(KEY, OTHER_KEY)
    assert _current_sink() is clean


def test_a_second_call_with_the_same_settings_keeps_the_exporter(monkeypatch):
    monkeypatch.setenv("NOINXTRACE_INGEST_KEY", KEY)
    assert noinxtrace.init_from_env() is True
    first = _current_sink()

    assert noinxtrace.init_from_env() is True
    assert _current_sink() is first
    assert first.diagnostics().closed is False


@pytest.mark.parametrize("change", ["key", "endpoint", "shutdown", "init"])
def test_a_replaced_exporter_is_shut_down(monkeypatch, sent, change):
    monkeypatch.setenv("NOINXTRACE_INGEST_KEY", KEY)
    noinxtrace.init_from_env()
    first = _current_sink()

    @noinxtrace.observe()
    def work():
        return 1

    work()
    if change == "key":
        monkeypatch.setenv("NOINXTRACE_INGEST_KEY", OTHER_KEY)
    elif change == "endpoint":
        monkeypatch.setenv("NOINXTRACE_ENDPOINT", "http://localhost:9000")
    elif change == "shutdown":
        noinxtrace.shutdown(timeout=5)
    else:
        noinxtrace.init()

    assert noinxtrace.init_from_env() is True
    assert _current_sink() is not first
    report = first.diagnostics()
    assert (report.closed, report.acked_spans, report.pending_spans) == (True, 1, 0)
    assert first._thread is not None
    assert not first._thread.is_alive()
