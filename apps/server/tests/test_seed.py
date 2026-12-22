"""Offline checks of the synthetic seed: targets, data shape and key handling."""

import inspect
import json
import re
from datetime import UTC, datetime

import pytest

from app import seed
from app.ingest.validation import validate_batch

ANCHOR = datetime(2026, 1, 5, 9, 0, 0, tzinfo=UTC)
KEY_LIKE = re.compile(r"nxt_[0-9a-f]{32}_[0-9a-f]{64}")


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://127.0.0.1:8000", ("127.0.0.1", 8000)),
        ("http://127.0.0.1", ("127.0.0.1", 8000)),
        ("http://[::1]:8000/", ("::1", 8000)),
        ("http://localhost:9000", ("localhost", 9000)),
    ],
)
def test_loopback_targets_are_accepted(url, expected):
    assert seed.check_api_target(url) == expected


@pytest.fixture
def inside_compose(monkeypatch):
    monkeypatch.setenv(seed.COMPOSE_MARKER_VARIABLE, seed.COMPOSE_MARKER)


def test_the_api_service_name_is_accepted_only_inside_compose(
    monkeypatch, inside_compose
):
    assert seed.check_api_target("http://api:8000") == ("api", 8000)
    monkeypatch.delenv(seed.COMPOSE_MARKER_VARIABLE)
    with pytest.raises(seed.SeedError):
        seed.check_api_target("http://api:8000")
    # Any other value of the marker does not count.
    monkeypatch.setenv(seed.COMPOSE_MARKER_VARIABLE, "yes")
    with pytest.raises(seed.SeedError):
        seed.check_api_target("http://api:8000")


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1:8000",
        "http://example.com",
        "http://127.0.0.1.example.com",
        "http://localhost.example.com",
        "http://api.example.com:8000",
        "http://0.0.0.0:8000",
        "http://127.0.0.2:8000",
        "http://10.0.0.5:8000",
        "http://2130706433:8000",
        "http://user:pass@127.0.0.1:8000",
        "http://127.0.0.1:8000/v1",
        "http://127.0.0.1:8000/?x=1",
        "http://127.0.0.1:8000/#x",
        "http://127.0.0.1:99999",
        "ftp://127.0.0.1",
        "127.0.0.1:8000",
        "",
    ],
)
def test_every_other_target_is_refused(url):
    with pytest.raises(seed.SeedError):
        seed.check_api_target(url)


@pytest.mark.parametrize(
    ("url", "accepted"),
    [
        ("postgresql+asyncpg://u:p@127.0.0.1/noinxtrace", True),
        ("postgresql+asyncpg://u:p@localhost/noinxtrace", True),
        ("postgresql+asyncpg://u:p@db/noinxtrace", False),
        ("postgresql+asyncpg://u:p@db.example.com/noinxtrace", False),
        ("postgresql+asyncpg://u:p@203.0.113.7/noinxtrace", False),
        # asyncpg applies the query string over the URL, so none is accepted.
        ("postgresql+asyncpg://u:p@127.0.0.1/noinxtrace?host=remote.example", False),
        ("postgresql+asyncpg://u:p@127.0.0.1/noinxtrace?hostaddr=203.0.113.7", False),
        ("postgresql+asyncpg://u:p@127.0.0.1/noinxtrace?port=6543", False),
        ("postgresql+asyncpg://u:p@127.0.0.1/noinxtrace?service=remote", False),
        ("postgresql+asyncpg://u:p@127.0.0.1/noinxtrace?ssl=require", False),
        ("postgresql+asyncpg://u:p@/noinxtrace?host=remote.example", False),
        # More than one host: the later ones would be tried on failure.
        ("postgresql+asyncpg://u:p@127.0.0.1,remote.example/noinxtrace", False),
        ("postgresql+asyncpg://u:p@127.0.0.1:5432,203.0.113.7:5432/noinxtrace", False),
    ],
)
def test_database_target_must_be_local(monkeypatch, url, accepted):
    monkeypatch.setenv("NOINXTRACE_DATABASE_URL", url)
    if accepted:
        seed.check_database_target()
    else:
        with pytest.raises(seed.SeedError) as refused:
            seed.check_database_target()
        assert "p@" not in str(refused.value)


def test_the_database_service_name_is_accepted_only_inside_compose(
    monkeypatch, inside_compose
):
    monkeypatch.setenv("NOINXTRACE_DATABASE_URL", "postgresql+asyncpg://u:p@db/x")
    seed.check_database_target()
    monkeypatch.setenv(
        "NOINXTRACE_DATABASE_URL", "postgresql+asyncpg://u:p@db/x?host=remote.example"
    )
    with pytest.raises(seed.SeedError):
        seed.check_database_target()
    monkeypatch.setenv("NOINXTRACE_DATABASE_URL", "postgresql+asyncpg://u:p@db/x")
    monkeypatch.delenv(seed.COMPOSE_MARKER_VARIABLE)
    with pytest.raises(seed.SeedError):
        seed.check_database_target()


def test_missing_database_setting_never_echoes_a_value(monkeypatch):
    monkeypatch.setenv("NOINXTRACE_DATABASE_URL", "mysql://u:hunter2@127.0.0.1/x")
    with pytest.raises(seed.SeedError) as refused:
        seed.check_database_target()
    assert "hunter2" not in str(refused.value)


def _all_spans(project_index):
    return [
        span
        for batch in seed.build_batches(project_index, ANCHOR)
        for span in batch["spans"]
    ]


@pytest.mark.parametrize("index", range(len(seed.PROJECTS)))
def test_batches_are_valid_v1_and_deterministic(index):
    first = seed.build_batches(index, ANCHOR)
    assert first == seed.build_batches(index, ANCHOR)
    assert len(first) == seed.TRACES_PER_PROJECT
    for batch in first:
        # The server's own validator accepts every batch unchanged.
        assert (
            validate_batch(json.loads(json.dumps(batch))).batch_id == batch["batch_id"]
        )
        assert len(batch["spans"]) == seed.SPANS_PER_TRACE


def test_the_anchor_alone_moves_the_data():
    moved = seed.build_batches(0, ANCHOR.replace(hour=10))
    original = seed.build_batches(0, ANCHOR)
    for before, after in zip(original, moved, strict=True):
        assert before["batch_id"] == after["batch_id"]
        assert [s["span_id"] for s in before["spans"]] == [
            s["span_id"] for s in after["spans"]
        ]
        assert [s["started_at"] for s in before["spans"]] != [
            s["started_at"] for s in after["spans"]
        ]


def test_projects_reuse_identifiers_with_different_content():
    first, second = _all_spans(0), _all_spans(1)
    assert [s["span_id"] for s in first] == [s["span_id"] for s in second]
    assert [s["trace_id"] for s in first] == [s["trace_id"] for s in second]
    assert len({s["span_id"] for s in first}) == len(first)
    assert [s["name"] for s in first] != [s["name"] for s in second]
    assert first != second


@pytest.mark.parametrize("index", range(len(seed.PROJECTS)))
def test_each_project_covers_nesting_errors_cancellation_and_unknown_usage(index):
    spans = _all_spans(index)
    by_id = {s["span_id"]: s for s in spans}
    depths = []
    for span in spans:
        depth, current = 0, span
        while current["parent_span_id"] is not None:
            current = by_id[current["parent_span_id"]]
            depth += 1
        depths.append(depth)
    assert max(depths) == 2
    assert {s["status"] for s in spans} == {"success", "error", "cancelled"}
    assert all(s["error"] for s in spans if s["status"] == "error")
    models = [s for s in spans if s["kind"] == "model"]
    assert any("usage" not in s for s in models)
    assert any("usage" in s for s in models)
    states = {s["input"]["state"] for s in models}
    assert states == {"captured", "masked", "omitted"}
    for span in spans:
        assert span["started_at"] >= "2026-01-05T09:00:00"
        # Children stay inside their parent.
        parent = by_id.get(span["parent_span_id"])
        if parent is not None:
            assert span["started_at"] >= parent["started_at"]


def test_only_synthetic_text_and_no_credential_shaped_values():
    text = json.dumps([seed.build_batches(i, ANCHOR) for i in range(2)])
    assert not KEY_LIKE.search(text)
    for word in ("password", "secret", "bearer", "api_key"):
        assert word not in text.lower()
    assert text.count("Synthetic") > 0


def test_fixed_seed_gives_fixed_identifiers():
    traces, spans = seed.layout()
    assert traces == seed.layout()[0]
    assert len(set(traces)) == seed.TRACES_PER_PROJECT
    assert len({span for group in spans for span in group}) == (
        seed.TRACES_PER_PROJECT * seed.SPANS_PER_TRACE
    )


def test_anchor_stays_inside_the_default_dashboard_window():
    now = datetime(2026, 6, 1, 12, 30, 45, 999, tzinfo=UTC)
    anchor = seed.anchor_from(now)
    assert anchor.microsecond == 0
    assert 0 < (now - anchor).total_seconds() < 24 * 3600


def test_keys_have_no_file_option_and_the_module_never_writes_a_file():
    assert not hasattr(seed, "write_key_file")
    with pytest.raises(SystemExit):
        seed.main(["--key-file", "keys.json"])
    source = inspect.getsource(seed)
    assert "open(" not in source and "tempfile" not in source


def test_main_refuses_a_remote_target_before_asking_for_a_password(monkeypatch, capsys):
    monkeypatch.setenv(
        "NOINXTRACE_DATABASE_URL", "postgresql+asyncpg://u:p@127.0.0.1/x"
    )

    def forbidden(*_):
        raise AssertionError("must not prompt")

    monkeypatch.setattr("builtins.input", forbidden)
    monkeypatch.setattr(seed.getpass, "getpass", forbidden)
    assert seed.main(["--api-url", "https://api.example.com"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "limited to" in captured.err


def test_main_needs_an_interactive_terminal(monkeypatch, capsys):
    monkeypatch.setenv(
        "NOINXTRACE_DATABASE_URL", "postgresql+asyncpg://u:p@127.0.0.1/x"
    )
    monkeypatch.setattr(seed.sys.stdin, "isatty", lambda: False)
    assert seed.main([]) == 1
    assert "interactive terminal" in capsys.readouterr().err
