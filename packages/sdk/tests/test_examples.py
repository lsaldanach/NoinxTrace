"""Run each example offline and prove that none can reach a network address."""

import importlib.util
import os
import re
import socket
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
EXAMPLES = ROOT / "examples"
SDK = ROOT / "packages" / "sdk"
SCRIPTS = (
    "01_basic_openai.py",
    "02_async_agent_tools.py",
    "03_rag_pipeline.py",
)
TRACE_LINE = re.compile(
    r"^Trace ID: [0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
    re.MULTILINE,
)
KEY_LIKE = re.compile(r"\bsk-[A-Za-z0-9_-]{16,}|\bnxt_[0-9a-f]{32}|Bearer\s+\S+")

pytestmark = pytest.mark.skipif(
    not EXAMPLES.is_dir(), reason="the examples need a full repository checkout"
)


@pytest.fixture
def examples(monkeypatch):
    monkeypatch.syspath_prepend(str(EXAMPLES))
    for name in ("OPENAI_API_KEY", "OPENAI_MODEL", "OPENAI_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    loaded = {}

    def load(script):
        spec = importlib.util.spec_from_file_location(
            "example_" + script[:2], EXAMPLES / script
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        loaded[script] = module
        return module

    yield load
    sys.modules.pop("_fakes", None)


def _clean_environment():
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("OPENAI_", "NOINXTRACE_"))
    }
    environment["PYTHONPATH"] = str(SDK)
    return environment


@pytest.mark.parametrize("script", SCRIPTS)
def test_script_runs_offline_prints_a_trace_id_and_no_secret(script):
    result = subprocess.run(
        [sys.executable, "-B", str(EXAMPLES / script)],
        capture_output=True,
        text=True,
        timeout=60,
        env=_clean_environment(),
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert TRACE_LINE.search(result.stdout)
    assert not KEY_LIKE.search(result.stdout)
    assert "synthetic-private-marker" not in result.stdout


def test_sources_hold_no_credential_shaped_text():
    for path in EXAMPLES.glob("*.py"):
        assert not KEY_LIKE.search(path.read_text(encoding="utf-8")), path.name


def test_basic_example_shows_states_unknown_usage_and_a_retry(examples):
    module = examples("01_basic_openai.py")
    spans, diagnostics = module.run_offline()
    models = [span for span in spans if span["kind"] == "model"]
    assert len({span["trace_id"] for span in spans}) == 1
    assert [span["parent_span_id"] is None for span in spans].count(True) == 1
    assert [("usage" in span) for span in models] == [True, False, True]
    from _fakes import capture_state

    assert [capture_state(span.get("input")) for span in models] == [
        "omitted",
        "captured",
        "masked",
    ]
    assert "synthetic-private-marker" not in str(spans)
    assert (diagnostics.retries, diagnostics.acked_spans) == (1, 4)
    assert diagnostics.dropped_spans == 0


def test_async_example_has_nested_tools_a_cancelled_branch_and_an_error(examples):
    module = examples("02_async_agent_tools.py")
    spans = module.run_offline()
    assert module.offline_checks(spans) == []
    by_id = {span["span_id"]: span for span in spans}
    read = next(span for span in spans if span["name"] == "demo.read_record")
    lookup = by_id[read["parent_span_id"]]
    assert lookup["name"] == "demo.lookup"
    assert by_id[lookup["parent_span_id"]]["name"] == "demo.agent"
    cancelled = [span for span in spans if span["status"] == "cancelled"]
    assert [span["name"] for span in cancelled] == ["demo.prefetch"]
    failed = [span for span in spans if span["status"] == "error"]
    assert {span["name"] for span in failed} == {"demo.agent", "demo.validate"}
    assert len({span["trace_id"] for span in spans}) == 3
    # The fake model reports no usage, so token counts stay unknown.
    assert all("usage" not in span for span in spans if span["kind"] == "model")


def test_rag_example_traces_retrieval_and_generation(examples):
    module = examples("03_rag_pipeline.py")
    spans, passed = module.run()
    assert passed == len(module.REVISION["cases"])
    from _fakes import capture_state

    models = [span for span in spans if span["kind"] == "model"]
    assert [capture_state(span.get("input")) for span in models] == [
        "captured",
        "omitted",
        "masked",
    ]
    for trace_id in {span["trace_id"] for span in spans}:
        kinds = [span["kind"] for span in spans if span["trace_id"] == trace_id]
        assert "agent" in kinds and "model" in kinds
    assert "synthetic-private-marker" not in str(spans)


def test_guard_blocks_connections_and_name_lookups_then_restores(examples):
    examples("01_basic_openai.py")
    from _fakes import NetworkAttempt, offline_guard

    names = (
        "create_connection",
        "getaddrinfo",
        "gethostbyname",
        "gethostbyname_ex",
        "getnameinfo",
    )
    methods = tuple(
        name
        for name in ("connect", "connect_ex", "sendto", "sendmsg")
        if hasattr(socket.socket, name)
    )
    before = [getattr(socket, name) for name in names]
    before_methods = [getattr(socket.socket, name) for name in methods]
    with offline_guard():
        with pytest.raises(NetworkAttempt):
            socket.create_connection(("127.0.0.1", 9))
        with pytest.raises(NetworkAttempt):
            socket.getaddrinfo("example.invalid", 80)
        with socket.socket() as sock, pytest.raises(NetworkAttempt):
            sock.connect(("127.0.0.1", 9))
        with socket.socket() as sock, pytest.raises(NetworkAttempt):
            sock.connect_ex(("127.0.0.1", 9))
        with pytest.raises(NetworkAttempt):
            socket.gethostbyname("example.invalid")
        with pytest.raises(NetworkAttempt):
            socket.gethostbyname_ex("example.invalid")
        with pytest.raises(NetworkAttempt):
            socket.getnameinfo(("127.0.0.1", 9), 0)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            with pytest.raises(NetworkAttempt):
                sock.sendto(b"x", ("127.0.0.1", 9))
            if hasattr(sock, "sendmsg"):
                with pytest.raises(NetworkAttempt):
                    sock.sendmsg([b"x"], [], 0, ("127.0.0.1", 9))
    assert [getattr(socket, name) for name in names] == before
    assert [getattr(socket.socket, name) for name in methods] == before_methods


def test_an_example_that_reaches_for_the_network_fails(examples):
    module = examples("03_rag_pipeline.py")
    from _fakes import NetworkAttempt

    def reaches_out():
        socket.create_connection(("192.0.2.1", 443), timeout=0.1)

    module._fake_model = reaches_out
    with pytest.raises(NetworkAttempt):
        module.main()


def test_examples_exit_non_zero_when_the_outcome_is_wrong(examples, capsys):
    rag = examples("03_rag_pipeline.py")
    wrong = {"version": 1, "cases": [dict(rag.REVISION["cases"][0])] * 2}
    wrong["cases"][0]["expected_output"] = "A different answer."
    rag.REVISION = wrong
    assert rag.main() == 1

    import _fakes

    basic = examples("01_basic_openai.py")
    original = _fakes.FakeTransport
    _fakes.FakeTransport = lambda **_: original()
    try:
        assert basic.main([]) == 1
    finally:
        _fakes.FakeTransport = original

    agent = examples("02_async_agent_tools.py")

    async def never_fails(reply, *, fail):
        return reply

    agent.validate = never_fails
    assert agent.cli([]) == 1
    assert "Check failed" in capsys.readouterr().err


def test_live_mode_needs_explicit_opt_in_and_refuses_without_a_key(examples, capsys):
    basic = examples("01_basic_openai.py")
    assert basic.main(["--unknown"]) == 2
    with pytest.raises(SystemExit, match="OPENAI_MODEL and OPENAI_API_KEY"):
        basic.main(["--live"])
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("name", ["OPENAI_BASE_URL", "OPENAI_API_BASE"])
@pytest.mark.parametrize(
    "value",
    [
        "https://example.com/v1",
        "http://127.0.0.1:8080",
        "https://api.openai.com.example.com",
        "https://api.openai.com@example.com",
        "",
    ],
)
def test_live_mode_refuses_a_base_url_override(examples, monkeypatch, name, value):
    basic = examples("01_basic_openai.py")
    monkeypatch.setenv("OPENAI_MODEL", "synthetic-model")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-not-a-key")
    monkeypatch.setenv(name, value)
    with pytest.raises(SystemExit, match="refuses " + name):
        basic.main(["--live"])


def test_live_mode_accepts_only_the_official_address_before_the_import(
    examples, monkeypatch
):
    basic = examples("01_basic_openai.py")
    monkeypatch.setenv("OPENAI_MODEL", "synthetic-model")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-not-a-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.openai.com/v1/")
    # The check passes. Stop at the optional import instead of calling out.
    monkeypatch.setitem(sys.modules, "openai", None)
    with pytest.raises(SystemExit, match="optional openai package"):
        basic.main(["--live"])
