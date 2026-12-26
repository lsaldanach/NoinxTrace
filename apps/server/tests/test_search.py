"""Search boundary tests with synthetic data and local doubles (no database)."""

import asyncio
import json
import logging
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from time import process_time
from types import SimpleNamespace
from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from app.api.v1 import read_access
from app.core.authorization import Role
from app.core.sessions import SessionPrincipal, SessionService, csrf_token
from app.core.settings import (
    SEARCH_CONCURRENCY_ENV,
    ReadLimitsSettings,
    SettingsError,
    load_auth_settings,
)
from app.db.admission import AdmissionBusy
from app.db.models import SpanSearchText
from app.evaluation.validation import check_content
from app.ingest import credentials, search_text
from app.ingest.search_text import MAX_BODY_CHARS, extract_text, search_rows
from app.main import create_app
from app.read import search
from app.read.cursors import UTC, Position, utc_text

PROJECT = UUID(int=1)
OTHER_PROJECT = UUID(int=2)
ACTOR = UUID(int=3)
NOW = datetime(2026, 12, 18, tzinfo=UTC)
SESSION = "A" * 43
PATH = "/v1/traces/search"
ORIGIN = "https://dashboard.test"
MARKER = "synthetic-private-marker-4711"


class ReadSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    def begin(self):
        return self

    async def execute(self, statement):
        assert str(statement).startswith(("SET TRANSACTION", "SET LOCAL"))


def body(**overrides):
    return json.dumps({"terms": [MARKER], **overrides}).encode()


@pytest.fixture
def search_client(auth_settings, peppers, monkeypatch):
    settings = auth_settings()
    app = create_app(settings=settings, peppers=peppers, session_factory=ReadSession)
    state = {
        "roles": {PROJECT: Role.OPERATOR, OTHER_PROJECT: Role.OPERATOR},
        "enabled": {PROJECT, OTHER_PROJECT},
        "calls": [],
        "slots": [],
        "busy": set(),
    }

    async def authenticate(self, db, token):
        return SessionPrincipal(ACTOR, "synthetic-reader", NOW + timedelta(hours=1))

    async def role_in_project(self, db, actor, project_id):
        assert actor == ACTOR
        return state["roles"].get(project_id)

    async def enabled(db, project_id):
        return project_id in state["enabled"]

    async def search_spans(db, project_id, window, params, after):
        state["calls"].append((project_id, window, params, after))
        hit = {"trace_id": str(UUID(int=7)), "span_id": str(UUID(int=8))}
        return [hit], Position(NOW, UUID(int=8))

    async def take_slot(db, scope, limit):
        state["slots"].append((scope, limit))
        if scope in state["busy"]:
            raise AdmissionBusy

    monkeypatch.setattr("app.api.v1.search.take_slot", take_slot)
    monkeypatch.setattr(SessionService, "authenticate", authenticate)
    monkeypatch.setattr(SessionService, "role_in_project", role_in_project)
    monkeypatch.setattr(read_access, "search_enabled", enabled)
    monkeypatch.setattr(search, "search_spans", search_spans)
    with TestClient(app, base_url=ORIGIN) as client:
        client.cookies.set(settings.session_cookie_name, SESSION)

        def post(content=None, *, project=PROJECT, headers=None, params=None):
            sent = {
                "Origin": ORIGIN,
                "X-CSRF-Token": csrf_token(SESSION),
                "Content-Type": "application/json",
            }
            sent.update(headers or {})
            query = {"project_id": str(project)} if params is None else params
            return client.post(
                PATH,
                params=query,
                content=body() if content is None else content,
                headers=sent,
            )

        yield post, state, client


def assert_error(response, status, code):
    assert response.status_code == status
    assert response.json() == {
        "code": code,
        "request_id": response.headers["x-request-id"],
    }
    assert response.headers["cache-control"] == "no-store"
    assert MARKER not in response.text


# --- request validation -------------------------------------------------------


def test_parse_applies_defaults_and_normalizes_the_window():
    params = search.parse_search(body())
    assert params.terms == (MARKER,)
    assert params.fields == ("input", "output")
    assert params.limit == search.DEFAULT_LIMIT
    assert params.cursor is None
    start, end = params.filters.window(NOW)
    assert end == NOW
    assert end - start == timedelta(days=31)

    full = search.parse_search(
        body(
            terms=["alpha beta", "gamma"],
            fields=["output"],
            started_from="2026-01-01T00:00:00Z",
            started_before="2026-01-31T00:00:00.5Z",
            limit=50,
            cursor="abc",
        )
    )
    assert full.fields == ("output",)
    assert full.limit == 50
    assert full.filters.window(NOW) == (
        datetime(2026, 1, 1, tzinfo=UTC),
        datetime(2026, 1, 31, 0, 0, 0, 500000, tzinfo=UTC),
    )


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"[]",
        b'"x"',
        b"{}",
        b'{"terms":[]}',
        b'{"terms":["ok"],"terms":["twice"]}',
        b'{"terms":["ok"],"project_id":"x"}',
        b'{"terms":["ok"],"regex":".*"}',
        b'{"terms":["ok"],"jsonpath":"$.a"}',
        b'{"terms":["ok"],"limit":NaN}',
        b'{"terms":["ok"],"limit":Infinity}',
        b'{"terms":["ok"],"limit":0}',
        b'{"terms":["ok"],"limit":51}',
        b'{"terms":["ok"],"limit":"5"}',
        b'{"terms":["ok"],"limit":true}',
        b'{"terms":["ok"],"limit":1.5}',
        b'{"terms":["ok"],"fields":[]}',
        b'{"terms":["ok"],"fields":["input","input"]}',
        b'{"terms":["ok"],"fields":["error"]}',
        b'{"terms":["ok"],"fields":"input"}',
        b'{"terms":"ok"}',
        b'{"terms":[1]}',
        b'{"terms":[null]}',
        b'{"terms":["a"]}',
        b'{"terms":[" lead"]}',
        b'{"terms":["trail "]}',
        b'{"terms":["--"]}',
        b'{"terms":["__"]}',
        b'{"terms":["bad\\u0000nul"]}',
        b'{"terms":["bad\\ntab"]}',
        b'{"terms":["bad\\ud800lone"]}',
        b'{"terms":["bad\\ufffdchar"]}',
        b'{"terms":["\\u007fdel1"]}',
        b'\xef\xbb\xbf{"terms":["ok"]}',
        b'{"terms":["\xff\xfe"]}',
        b'{"terms":["ok"],"started_from":"2026-01-01"}',
        b'{"terms":["ok"],"started_from":"2026-01-01T00:00:00+00:00"}',
        b'{"terms":["ok"],"started_from":1}',
        b'{"terms":["ok"],"started_before":"1999-01-01T00:00:00Z"}',
        (
            b'{"terms":["ok"],"started_from":"2026-01-02T00:00:00Z",'
            b'"started_before":"2026-01-01T00:00:00Z"}'
        ),
        (
            b'{"terms":["ok"],"started_from":"2026-01-01T00:00:00Z",'
            b'"started_before":"2026-03-01T00:00:00Z"}'
        ),
        b'{"terms":["ok"],"cursor":' + b'"' + b"x" * 257 + b'"}',
        b"[" * 6000,
    ],
)
def test_parse_rejects_unbounded_ambiguous_or_operator_input(raw):
    with pytest.raises(ValueError) as rejected:
        search.parse_search(raw)
    # A rejection never chains the cause, which could quote submitted terms.
    assert rejected.value.__cause__ is None
    assert rejected.value.__suppress_context__


def test_parse_bounds_term_count_and_length():
    search.parse_search(body(terms=["ab"] * search.MAX_TERMS))
    search.parse_search(body(terms=["x" * search.MAX_TERM_CHARS]))
    with pytest.raises(ValueError):
        search.parse_search(body(terms=["ab"] * (search.MAX_TERMS + 1)))
    with pytest.raises(ValueError):
        search.parse_search(body(terms=["x" * (search.MAX_TERM_CHARS + 1)]))


def test_operator_text_is_plain_data_in_a_bound_phrase_query():
    # Operators and wildcards are accepted as ordinary characters. They never
    # reach the query as syntax because phraseto_tsquery ignores them.
    params = search.parse_search(body(terms=["a & b | !c <-> d:*", "'; DROP TABLE x"]))
    statement = search._tsquery(params.terms)
    compiled = statement.compile(dialect=postgresql.dialect())
    assert "phraseto_tsquery" in str(compiled)
    assert "to_tsquery(" not in str(compiled).replace("phraseto_tsquery(", "")
    assert "DROP" not in str(compiled)
    assert "a & b" not in str(compiled)
    assert set(compiled.params.values()) >= set(params.terms)


# --- projection ---------------------------------------------------------------


def test_projection_keeps_only_captured_non_redacted_text():
    kept = extract_text(
        {
            "state": "captured",
            "value": {"role": "user", "content": ["Hello  there", {"x": "World"}]},
        }
    )
    assert kept == "user Hello there World"
    assert extract_text({"state": "truncated", "value": "partial text"}) == (
        "partial text"
    )
    for hidden in (
        None,
        {"state": "masked"},
        {"state": "omitted"},
        {"state": "captured"},
        {"state": "masked", "value": "hidden"},
        {"state": "omitted", "value": "hidden"},
        {"state": "captured", "value": None},
        {"state": "captured", "value": 12},
        {"state": "captured", "value": ["", "   ", {"a": 1, "b": True}]},
        {"state": "unknown", "value": "x"},
        "captured",
        [],
    ):
        assert extract_text(hidden) is None


def test_projection_excludes_keys_credentials_and_control_characters():
    secret = "sk-" + "a1B2c3D4" * 4
    kept = extract_text(
        {
            "state": "captured",
            "value": {
                "label": "visible text",
                "a": secret,
                "b": "Authorization: Bearer " + "x" * 24,
                "c": "nxt_" + "0" * 32 + "_secretsecretsecret",
                "d": "password = hunter22222",
                "e": "-----BEGIN RSA PRIVATE KEY-----",
                "f": "eyJhbGciOiJI.eyJzdWIiOiIx.c2lnbmF0dXJl",
                "g": "line\x00one\x07two\nthree",
            },
        }
    )
    assert kept == "visible text line one two three"
    assert "label" not in kept


def test_projection_skips_values_under_credential_keys():
    kept = extract_text(
        {
            "state": "captured",
            "value": {
                "note": "keep this",
                "Password": "plain words here",
                "passage": "kept because short names match whole words only",
                "api-key": "two words",
                "X_Auth_Token": "two words",
                "headers": {
                    "Authorization": "plain words",
                    "Cookie": ["a b", "c d"],
                    "content": "kept header text",
                },
                "session_id": "s1",
                "sessionId": "s2",
                "client_secret": {"nested": {"deep": "hidden deep"}},
                "private-key": "pk words",
                "credentials": [{"user": "hidden user"}],
                "items": [{"token": "hidden", "text": "visible item"}],
            },
        }
    )
    assert kept == (
        "keep this kept because short names match whole words only "
        "kept header text visible item"
    )
    assert extract_text({"state": "captured", "value": ["plain", "list"]}) == (
        "plain list"
    )
    assert extract_text({"state": "captured", "value": {"token": "just words"}}) is None


@pytest.mark.parametrize(
    "text",
    [
        '{"password": "hunter22222"}',
        r"{\"api_key\": \"hunter22222\"}",
        "{'token': 'hunter22222'}",
        "sk_live_" + "a1B2c3D4" * 2,
        "use rk_live_" + "Zy9" * 6,
        "sk_test_" + "0123456789abcdef",
        "AIza" + "Sy" * 17 + "_-x",
        "postgres://app:hunter22@db.internal:5432/main",
        "see https://user:p4ss@example.test/x",
        "redis://:" + "synthetic-pass@cache.internal:6379/0",
        "Authorization: Basic dXNlcjpwYXNzd29yZA==",
        "basic QWxhZGRpbjpvcGVuIHNlc2FtZQ",
        "xoxb-" + "1234567890-abcdef",
    ],
)
def test_projection_drops_provider_shaped_values(text):
    assert extract_text({"state": "captured", "value": [text, "kept words"]}) == (
        "kept words"
    )


@pytest.mark.parametrize(
    "text",
    [
        "a basic understanding of search",
        "Basic JavaScript",
        "https://example.test/path?next=a@b",
        "mailto:someone@example.test",
        "sk_live is not a key",
        "the AIza prefix alone",
    ],
)
def test_projection_keeps_ordinary_prose_near_credential_words(text):
    assert extract_text({"state": "captured", "value": text}) == text


@pytest.mark.parametrize(
    ("text", "detected"),
    [
        ("x://user:pass@example.test", True),
        ("a0.+-" * 4096 + "://user:pass@example.test", True),
        ("1-a://user:pass@example.test", True),
        ("\u00e9-a://user:pass@example.test", True),
        ("1a://user:pass@example.test", False),
        ("\u00e9a://user:pass@example.test", False),
        ("a://user@example.test", False),
        ("a://:pass@example.test", True),
        ("a://:@example.test", False),
        ("a://user:pass/path@example.test", False),
        ("pre-eyJabcdefgh.abcdefgh.abcdefgh", True),
        ("preeyJabcdefgh.abcdefgh.abcdefgh", False),
        ("eyJabcdefg.abcdefgh.abcdefgh", False),
        ("eyJabcdefgh.abcdefg.abcdefgh", False),
        ("eyJabcdefgh.abcdefgh.abcdefg", False),
        ("BASIC\tABCDEFGHIJ+1", True),
        ("Basic abcdefghijkl", False),
        ("BEARER\t" + "a" * 16, True),
        ("Bearer " + "a" * 15, False),
        ("demoApi-Key \t= \t123456", True),
        ("demoApi-Key \t= \t12345", False),
    ],
)
def test_credential_detection_preserves_previous_classification(text, detected):
    assert bool(credentials._CREDENTIAL.search(text)) is detected


@pytest.mark.parametrize(
    ("prefix", "repeat", "suffix"),
    [
        pytest.param("", "a.", "", id="url-scheme"),
        pytest.param("", "x://user:pass/", "", id="url-userinfo"),
        pytest.param("", "x://:pass/", "", id="url-empty-user"),
        pytest.param("", "eyJ-", ".abcdefgh.abcdefg", id="jwt"),
        pytest.param("basic ", "A", "!", id="basic-marker"),
        pytest.param("bearer", "\t ", "too-short", id="bearer"),
        pytest.param("-----BEGIN ", "A ", "PRIVATE KE", id="private-key"),
        pytest.param("password", "\t ", ";", id="key-separator"),
        pytest.param("password =", "\t ", "short", id="key-value"),
        pytest.param("", "nxt_" + "0" * 32 + "_ ", "", id="ingest-key"),
        pytest.param("", "sk-" + "a" * 15 + " ", "", id="provider-key"),
        pytest.param("", "AKIA" + "A" * 16 + "a ", "", id="access-key"),
        pytest.param("", "ghp_" + "a" * 19 + " ", "", id="github-token"),
        pytest.param("", "github_pat_" + "a" * 19 + " ", "", id="github-pat"),
        pytest.param("", "xoxb-" + "a" * 9 + " ", "", id="slack-token"),
        pytest.param("", "sk_test_" + "a" * 7 + " ", "", id="stripe-key"),
        pytest.param("", "AIza" + "a" * 34 + " ", "", id="google-key"),
        pytest.param("", "pass ", "", id="short-name"),
        pytest.param("pwd", "\t ", ";", id="short-name-separator"),
        pytest.param("", "access_key_id", "", id="access-key-name"),
        pytest.param("", "?sig=abc ", "", id="signed-url"),
        pytest.param("", "cookie:", "", id="cookie"),
        pytest.param("", "cookie: " + "a" * 128 + " ", "", id="cookie-name"),
        pytest.param("", "hooks.slack.com/services/a.", "", id="slack-webhook"),
        pytest.param("", "glpat-" + "a" * 19 + " ", "", id="gitlab-token"),
        pytest.param("", "ya29." + "a" * 15 + " ", "", id="oauth-token"),
        pytest.param("", "4111 1111 1111 1112 ", "", id="card-checksum"),
        pytest.param("", "4001 ", "", id="card-groups"),
        pytest.param("", "1234567890123-", "", id="card-run"),
        pytest.param("4", "4", "", id="long-number"),
    ],
)
def test_credential_scan_is_fast_on_256_kib_near_misses(prefix, repeat, suffix):
    # Try a smaller input first so a regression can fail before scanning 256 KiB.
    for kib, ceiling in ((32, 0.5), (256, 2.0)):
        width = kib * 1024 - len(prefix) - len(suffix)
        padding = (repeat * (width // len(repeat) + 1))[:width]
        text = prefix + padding + suffix
        started = process_time()
        matched = credentials.has_credential_shape(text)
        elapsed = process_time() - started
        assert not matched
        assert elapsed < ceiling, f"{kib} KiB took {elapsed:.3f} CPU seconds"


def test_projection_drops_everyday_credential_names_and_card_numbers():
    card = "4111 " + "1111 " * 2 + "1111"
    value = {
        "DB_PWD": "plain words",
        "userPin": "plain words",
        "connection_string": "plain words",
        "a": card,
        "b": "Cookie: " + "sid=synthetic",
        "c": "pass=" + "synthetic-value",
        "passage": "kept one",
        "author": "kept two",
        "shipping": "kept three",
        "order": "4111" + "1111" * 2 + "1112",
        "pass_rate": "kept four",
        "verdict": "pass: completed",
    }
    assert extract_text({"state": "captured", "value": value}) == (
        f"kept one kept two kept three {value['order']} kept four pass: completed"
    )


def test_evaluation_content_accepts_flags_and_rates_under_short_names():
    for value in (
        {"pass": True},
        {"pass_rate": 0.9},
        {"session_count": 3},
        {"password": None},
        [{"auth": False}],
    ):
        check_content(value)
    for value in ({"pass": "words"}, {"user_pin": 1234}, {"password": {"a": True}}):
        with pytest.raises(ValueError, match="sensitive JSON key"):
            check_content(value)


class OptInSession:
    def __init__(self, enabled):
        self.enabled = enabled
        self.statements = []

    async def scalar(self, statement):
        self.statements.append("scalar")
        return self.enabled

    async def execute(self, statement):
        self.statements.append("execute")


def test_record_search_text_extracts_nothing_without_the_opt_in(monkeypatch):
    def forbidden(*_):
        raise AssertionError("text of a project without the opt-in was processed")

    monkeypatch.setattr(search_text, "search_rows", forbidden)
    span = (UUID(int=11), UUID(int=10), NOW, {"input": captured_text("x")})
    for enabled in (False, None):
        db = OptInSession(enabled)
        asyncio.run(search_text.record_search_text(db, PROJECT, [span]))
        # The advisory lock and the flag check only: no insert.
        assert db.statements == ["execute", "scalar"]
    # No new spans, or none with a capture value (masked, omitted, absent): not
    # even the lock is taken.
    db = OptInSession(True)
    hidden = (UUID(int=12), UUID(int=10), NOW, {"input": {"state": "masked"}})
    for spans in ([], [hidden], [(*hidden[:3], {})]):
        asyncio.run(search_text.record_search_text(db, PROJECT, spans))
    assert db.statements == []


def test_record_search_text_projects_after_the_opt_in():
    span = (UUID(int=11), UUID(int=10), NOW, {"input": captured_text("kept words")})
    db = OptInSession(True)
    asyncio.run(search_text.record_search_text(db, PROJECT, iter([span])))
    assert db.statements == ["execute", "scalar", "execute"]


def captured_text(value):
    return {"state": "captured", "value": value}


def test_projection_is_bounded():
    body_text = extract_text(
        {"state": "captured", "value": ["word " * 4000 for _ in range(10)]}
    )
    assert body_text is not None
    assert len(body_text) <= MAX_BODY_CHARS


def test_search_rows_are_per_field_and_skip_hidden_fields():
    trace, span = UUID(int=10), UUID(int=11)
    at = datetime(2026, 1, 1, tzinfo=UTC)
    rows = search_rows(
        PROJECT,
        [
            (
                span,
                trace,
                at,
                {
                    "input": {"state": "captured", "value": "visible prompt"},
                    "output": {"state": "masked"},
                },
            ),
            (UUID(int=12), trace, at, {"input": {"state": "omitted"}}),
            (UUID(int=13), trace, at, {}),
        ],
    )
    assert rows == [
        {
            "project_id": PROJECT,
            "span_id": span,
            "field": "input",
            "trace_id": trace,
            "started_at": at,
            "body": "visible prompt",
        }
    ]


def test_snippets_are_plain_bounded_excerpts():
    text = ("lorem " * 40) + "Needle <b>bold</b> & more " + ("ipsum " * 40)
    snippet = search.make_snippet(text, ("needle",))
    assert "Needle <b>bold</b> & more" in snippet  # text, never markup we add
    assert len(snippet) <= search.SNIPPET_CHARS + 2
    assert snippet.startswith("…")
    assert snippet.endswith("…")
    assert search.make_snippet("short text", ("absent",)) == "short text"
    assert len(search.make_snippet("x " * 1000, ("zz",))) <= search.SNIPPET_CHARS + 1


# --- authorization and the HTTP surface ---------------------------------------


def test_search_requires_a_session_origin_and_csrf_proof(search_client):
    post, state, client = search_client
    assert post().status_code == 200
    assert_error(post(headers={"Origin": "https://attacker.test"}), 403, "forbidden")
    assert_error(post(headers={"X-CSRF-Token": "x"}), 403, "forbidden")
    client.cookies.clear()
    assert_error(post(), 401, "unauthenticated")
    assert len(state["calls"]) == 1


def test_search_conceals_roles_foreign_projects_and_missing_opt_in(search_client):
    post, state, _ = search_client
    state["roles"][PROJECT] = Role.VIEWER
    assert_error(post(), 404, "forbidden")
    state["roles"][PROJECT] = Role.OPERATOR
    del state["roles"][OTHER_PROJECT]
    assert_error(post(project=OTHER_PROJECT), 404, "forbidden")
    assert_error(post(project=UUID(int=99)), 404, "forbidden")
    state["enabled"].discard(PROJECT)
    assert_error(post(), 404, "forbidden")
    state["enabled"].add(PROJECT)
    state["roles"][PROJECT] = Role.ADMIN
    assert post().status_code == 200
    assert not [call for call in state["calls"] if call[0] != PROJECT]


def test_search_scope_comes_from_the_query_and_never_from_the_body(search_client):
    post, state, _ = search_client
    assert_error(post(body(project_id=str(OTHER_PROJECT))), 400, "malformed_json")
    for params in (
        {},
        {"project_id": "not-a-uuid"},
        {"project_id": str(PROJECT), "terms": MARKER},
        [("project_id", str(PROJECT)), ("project_id", str(OTHER_PROJECT))],
        {"project_id": str(PROJECT), "limit": "5"},
    ):
        response = post(params=params)
        assert response.status_code in (400, 404)
        assert MARKER not in response.text
    assert state["calls"] == []


def test_search_bounds_the_body_before_parsing(search_client):
    post, state, _ = search_client
    assert_error(post(b"x" * 9000), 413, "payload_too_large")
    assert_error(
        post(headers={"Content-Type": "text/plain"}), 415, "unsupported_media_type"
    )
    assert_error(post(b'{"terms":["ok"],'), 400, "malformed_json")
    assert_error(post(body(limit=51)), 400, "malformed_json")
    assert state["calls"] == []


def test_search_passes_validated_parameters_and_binds_cursors(search_client):
    post, state, _ = search_client
    first = post(body(limit=1, fields=["input"]))
    assert first.status_code == 200
    cursor = first.json()["next_cursor"]
    assert cursor
    assert first.json()["hits"]

    project, window, params, after = state["calls"][0]
    assert project == PROJECT
    assert params.terms == (MARKER,)
    assert params.fields == ("input",)
    assert after is None
    assert window[1] - window[0] == timedelta(days=31)

    again = post(body(limit=1, fields=["input"], cursor=cursor))
    assert again.status_code == 200
    assert state["calls"][1][3] == Position(NOW, UUID(int=8))
    # The default window is anchored by the cursor, not recomputed.
    assert state["calls"][1][1] == window

    for changed in (
        body(limit=1, fields=["input"], cursor=cursor, terms=["another"]),
        body(limit=1, fields=["output"], cursor=cursor),
        body(limit=1, fields=["input"], cursor=cursor[:-2] + "AA"),
        body(
            limit=1,
            fields=["input"],
            cursor=cursor,
            started_from="2026-01-01T00:00:00Z",
        ),
    ):
        assert_error(post(changed), 400, "malformed_json")
    foreign = post(
        body(limit=1, fields=["input"], cursor=cursor), project=OTHER_PROJECT
    )
    assert_error(foreign, 400, "malformed_json")
    assert len(state["calls"]) == 2


def test_search_rechecks_access_on_every_page(search_client):
    post, state, _ = search_client
    cursor = post(body(limit=1)).json()["next_cursor"]
    state["roles"][PROJECT] = Role.VIEWER
    assert_error(post(body(limit=1, cursor=cursor)), 404, "forbidden")
    state["roles"][PROJECT] = Role.OPERATOR
    state["enabled"].discard(PROJECT)
    assert_error(post(body(limit=1, cursor=cursor)), 404, "forbidden")
    assert len(state["calls"]) == 1


def test_search_returns_404_when_the_query_sees_no_opt_in(search_client, monkeypatch):
    post, _, _ = search_client

    async def revoked(db, project_id, window, params, after):
        return None

    monkeypatch.setattr(search, "search_spans", revoked)
    assert_error(post(), 404, "forbidden")


def test_search_terms_and_snippets_never_reach_logs(search_client, monkeypatch, caplog):
    post, state, _ = search_client
    caplog.set_level(logging.DEBUG)

    async def explode(db, project_id, window, params, after):
        raise RuntimeError(f"synthetic failure with {MARKER}")

    secret_snippet = f"snippet {MARKER}"

    async def leaky_free(db, project_id, window, params, after):
        return [{"matches": [{"snippet": secret_snippet}]}], None

    responses = [
        post(),
        post(b"{"),
        post(body(limit=0)),
        post(body(terms=["x" * 100])),
        post(headers={"Origin": "https://attacker.test"}),
        post(project=UUID(int=99)),
        post(body(unexpected=MARKER)),
        post(headers={"Content-Type": "text/plain"}),
    ]
    monkeypatch.setattr(search, "search_spans", explode)
    failed = post()
    assert_error(failed, 500, "temporarily_unavailable")
    monkeypatch.setattr(search, "search_spans", leaky_free)
    assert post().status_code == 200
    assert responses[0].status_code == 200
    assert state["calls"]

    for record in caplog.records:
        rendered = " ".join(
            [
                record.getMessage(),
                str(record.args),
                record.exc_text or "",
                str(record.__dict__.get("extra", "")),
            ]
        )
        assert MARKER not in rendered
        assert secret_snippet not in rendered
        assert record.exc_info is None


# --- per-project read concurrency --------------------------------------------


def test_search_returns_429_when_the_project_share_is_used(search_client):
    post, state, _ = search_client
    state["busy"].add(f"search:{PROJECT}")
    busy = post()
    assert_error(busy, 429, "rate_limited")
    assert busy.headers["retry-after"] == "1"
    assert state["slots"] == [(f"search:{PROJECT}", 2)]
    assert state["calls"] == []
    assert post(project=OTHER_PROJECT).status_code == 200
    state["busy"].clear()
    assert post().status_code == 200


def test_search_share_is_taken_only_after_authorization(search_client):
    post, state, _ = search_client
    state["roles"][OTHER_PROJECT] = Role.VIEWER
    assert_error(post(project=OTHER_PROJECT), 404, "forbidden")
    assert_error(post(project=UUID(int=77)), 404, "forbidden")
    assert_error(post(params={"project_id": "x"}), 404, "forbidden")
    assert state["calls"] == state["slots"] == []


def test_search_share_setting_is_validated_and_defaults_to_two(monkeypatch):
    assert ReadLimitsSettings().search_per_project == 2
    base = {"NOINXTRACE_ALLOWED_ORIGINS": ORIGIN}
    assert load_auth_settings(base).read_limits.search_per_project == 2
    loaded = load_auth_settings({**base, SEARCH_CONCURRENCY_ENV: "5"})
    assert loaded.read_limits.search_per_project == 5
    for bad in ("0", "33", "x", "-1"):
        with pytest.raises(SettingsError):
            load_auth_settings({**base, SEARCH_CONCURRENCY_ENV: bad})


# --- SQL shape ----------------------------------------------------------------


class RecordingSession:
    def __init__(self, enabled, key_rows, text_rows, *, empty_term=False):
        self.scalars = [enabled, empty_term]
        self.results = [key_rows, text_rows]
        self.statements = []

    async def scalar(self, statement):
        self.statements.append(statement)
        return self.scalars.pop(0)

    async def execute(self, statement):
        self.statements.append(statement)
        rows = self.results.pop(0)
        return SimpleNamespace(all=lambda: rows)


def run_search(db, params, after=None):
    window = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC))
    return asyncio.run(search.search_spans(db, PROJECT, window, params, after))


def test_search_query_is_scoped_flagged_parameterized_and_paged():
    at = datetime(2026, 1, 15, tzinfo=UTC)

    def key(number):
        return SimpleNamespace(
            span_id=UUID(int=number), trace_id=UUID(int=100 + number), started_at=at
        )

    params = search.parse_search(body(terms=[MARKER, "second term"], limit=2))
    db = RecordingSession(
        True,
        [key(3), key(2), key(1)],
        [
            SimpleNamespace(span_id=UUID(int=3), field="input", body=f"a {MARKER} b"),
            SimpleNamespace(span_id=UUID(int=3), field="output", body=f"{MARKER} z"),
            SimpleNamespace(span_id=UUID(int=2), field="input", body=f"{MARKER}"),
        ],
    )
    hits, last = run_search(db, params, Position(at, UUID(int=9)))
    assert last == Position(at, UUID(int=2))
    assert [hit["span_id"] for hit in hits] == [str(UUID(int=3)), str(UUID(int=2))]
    assert [m["field"] for m in hits[0]["matches"]] == ["input", "output"]
    assert hits[0]["matches"][0]["snippet"] == f"a {MARKER} b"
    assert hits[0]["started_at"] == utc_text(at)

    flag, lexemes, keys, texts = db.statements
    compiled = [
        statement.compile(dialect=postgresql.dialect())
        for statement in (flag, keys, texts)
    ]
    probe = lexemes.compile(dialect=postgresql.dialect())
    for item in (*compiled, probe):
        assert MARKER not in str(item)
        assert "second term" not in str(item)
    assert "projects.search_text_enabled" in str(compiled[0])
    # The lexeme probe never evaluates phraseto_tsquery, so it cannot emit the
    # NOTICE that quotes a term. Terms are bound parameters.
    assert "to_tsvector" in str(probe)
    assert "phraseto_tsquery" not in str(probe)
    assert {MARKER, "second term"} <= set(probe.params.values())
    for item in compiled[1:]:
        text = str(item)
        assert "span_search_text.project_id = " in text
        assert "span_search_text.document @@ " in text
        assert "span_search_text.field IN " in text
        assert "phraseto_tsquery" in text
        assert "ts_headline" not in text
        assert PROJECT in item.params.values()
        assert MARKER in item.params.values()
    key_sql = str(compiled[1])
    assert "projects.search_text_enabled IS true" in key_sql
    assert "JOIN spans ON spans.project_id = span_search_text.project_id" in key_sql
    assert "span_search_text.started_at >= " in key_sql
    assert "span_search_text.started_at < " in key_sql
    assert "(span_search_text.started_at, span_search_text.span_id) < " in key_sql
    assert "ORDER BY span_search_text.started_at DESC" in key_sql
    assert 3 in compiled[1].params.values()  # page size plus one probe row


def test_search_without_opt_in_runs_no_text_query_and_no_hits():
    db = RecordingSession(False, [], [])
    assert run_search(db, search.parse_search(body())) is None
    assert len(db.statements) == 1
    empty = RecordingSession(True, [], [])
    assert run_search(empty, search.parse_search(body())) == ([], None)
    assert len(empty.statements) == 3


def test_search_rejects_a_term_without_lexemes_before_the_match_query():
    db = RecordingSession(True, [], [], empty_term=True)
    with pytest.raises(search.InvalidTerm) as raised:
        run_search(db, search.parse_search(body(terms=[MARKER, "second"])))
    assert MARKER not in str(raised.value) and MARKER not in repr(raised.value.args)
    # Only the opt-in check and the lexeme probe ran: no match query, no phrase query.
    assert len(db.statements) == 2
    assert "phraseto_tsquery" not in str(db.statements[1].compile())


def test_search_http_maps_a_lexeme_free_term_to_the_generic_400(
    search_client, monkeypatch
):
    post, state, _ = search_client

    async def no_lexemes(db, project_id, window, params, after):
        raise search.InvalidTerm

    monkeypatch.setattr(search, "search_spans", no_lexemes)
    assert_error(post(), 400, "malformed_json")
    assert state["calls"] == []


# --- migration ----------------------------------------------------------------


def test_search_revision_has_reversible_sql(monkeypatch):
    monkeypatch.setenv("NOINXTRACE_DATABASE_URL", "postgresql+asyncpg://")
    config = Config(Path(__file__).resolve().parents[1] / "alembic.ini")
    scripts = ScriptDirectory.from_config(config)
    assert scripts.get_revision("0007_search_text").down_revision == "0006_token_costs"

    config.output_buffer = StringIO()
    command.upgrade(config, "0006_token_costs:0007_search_text", sql=True)
    upgrade = config.output_buffer.getvalue()
    assert "ADD COLUMN search_text_enabled BOOLEAN DEFAULT false NOT NULL" in upgrade
    assert "CREATE TABLE span_search_text" in upgrade
    assert (
        "GENERATED ALWAYS AS (to_tsvector('simple'::regconfig, body)) STORED" in upgrade
    )
    assert "REFERENCES spans (project_id, span_id) ON DELETE CASCADE" in upgrade
    assert "USING gin (document)" in upgrade
    assert "span_search_text" in str(
        CreateTable(SpanSearchText.__table__).compile(dialect=postgresql.dialect())
    )

    config.output_buffer = StringIO()
    command.downgrade(config, "0007_search_text:0006_token_costs", sql=True)
    downgrade = config.output_buffer.getvalue()
    assert downgrade.index("DROP TABLE span_search_text;") < downgrade.index(
        "DROP COLUMN search_text_enabled;"
    )
