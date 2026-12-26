"""Drive the offline demo through the SDK, ASGI app and PostgreSQL."""

import asyncio
import json
import socket
import sys
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from threading import Thread
from time import monotonic
from warnings import warn

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import NullPool, select
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.bootstrap import create_first_administrator
from app.core.passwords import PasswordService
from app.db.models import BrowserSession, IngestKey, Span, Trace
from app.db.session import create_session_factory
from app.main import create_app

USERNAME = "synthetic-admin"
PASSWORD = "synthetic demo administrator password"
INGEST_PATH = "/v1/ingest"


@pytest.fixture
def demo(monkeypatch):
    parents = Path(__file__).resolve().parents
    if len(parents) < 5:
        pytest.skip("the demo requires a full repository checkout")
    root = parents[4]
    example = root / "examples" / "02_async_agent_tools.py"
    if not example.is_file():
        pytest.skip(
            "the demo requires a full repository checkout outside the server-only image"
        )
    monkeypatch.syspath_prepend(str(root / "packages" / "sdk"))
    spec = spec_from_file_location("offline_demo", example)
    module = module_from_spec(spec)
    loaded_before = set(sys.modules)
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        # Keep the SDK isolated to these tests. The server installs independently.
        for name in set(sys.modules) - loaded_before:
            if name == "noinxtrace" or name.startswith("noinxtrace."):
                del sys.modules[name]


@contextmanager
def loopback_api(client, ingested):
    """Bridge SDK HTTP to the real ASGI app and discard the first ingest reply."""

    class Handler(BaseHTTPRequestHandler):
        def dispatch(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            client.cookies.clear()
            response = client.request(
                self.command, self.path, headers=dict(self.headers), content=body
            )
            if self.path == INGEST_PATH:
                ingested.append((body, response.status_code, response.json()))
                if len(ingested) == 1:
                    # The commit finished. Close the connection without an ACK.
                    return
            self.send_response(response.status_code)
            cookies = response.headers.get_list("set-cookie")
            for cookie in cookies:
                self.send_header("Set-Cookie", cookie)
            self.send_header("Content-Length", str(len(response.content)))
            self.end_headers()
            self.wfile.write(response.content)

        do_GET = do_POST = do_DELETE = dispatch

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


def test_pg_offline_demo_waterfall_redaction_and_retry(
    migrated_database, auth_settings, peppers, demo, monkeypatch, capsys
):
    settings = auth_settings(
        allowed_origins=frozenset({demo.DASHBOARD_ORIGIN}), cookie_secure=False
    )
    engine = create_async_engine(
        migrated_database, poolclass=NullPool, hide_parameters=True
    )
    sessions = create_session_factory(engine)

    async def prepare():
        await create_first_administrator(
            sessions,
            PasswordService(settings.passwords),
            username=USERNAME,
            password=PASSWORD,
            project_name=demo.PROJECT_NAME,
        )

    async def persisted():
        async with sessions() as db:
            key = (await db.scalars(select(IngestKey))).one()
            session = (await db.scalars(select(BrowserSession))).one()
            assert key.revoked_at is not None and session.revoked_at is not None
            assert 0 < (key.expires_at - key.created_at).total_seconds() <= 300
            spans = (await db.scalars(select(Span))).all()
            traces = (await db.scalars(select(Trace))).all()
            return str(key.project_id), spans, traces

    ingested = []
    try:
        asyncio.run(prepare())
        app = create_app(settings=settings, peppers=peppers, session_factory=sessions)
        with TestClient(app, base_url=f"http://{demo.API_HOST}") as client:
            with loopback_api(client, ingested) as port:
                monkeypatch.setattr(demo, "API_PORT", port)
                monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
                monkeypatch.setattr("builtins.input", lambda _: USERNAME)
                monkeypatch.setattr(demo, "getpass", lambda _: PASSWORD)
                demo.main()

            captured = capsys.readouterr()
            assert captured.out == "Seeded two demo traces (10 acknowledged spans).\n"
            assert captured.err == ""
            project_id, stored_spans, traces = asyncio.run(persisted())
            assert len(stored_spans) == 10
            assert sorted((row.span_count, row.error_count) for row in traces) == [
                (5, 0),
                (5, 2),
            ]
            for span in stored_spans:
                assert str(span.project_id) == project_id
                if span.kind == "model":
                    assert span.input == span.output == {"state": "masked"}
                if span.status == "error":
                    assert span.error == {"class": "DemoToolError"}

            signed_in = client.post(
                "/v1/session",
                headers={"Origin": demo.DASHBOARD_ORIGIN},
                json={"username": USERNAME, "password": PASSWORD},
            )
            assert signed_in.status_code == 200
            for trace in traces:
                detail = client.get(
                    f"/v1/traces/{trace.trace_id}", params={"project_id": project_id}
                )
                assert detail.status_code == 200
                assert (
                    demo.PRIVATE_MARKER not in detail.text
                    and demo.REPLY not in detail.text
                )
                body = detail.json()
                assert body["trace"]["partial"] is False
                root, lookup, read, model, validate = body["spans"]
                assert [span["name"] for span in body["spans"]] == [
                    "demo.agent",
                    "demo.lookup",
                    "demo.read_record",
                    "openai.chat.completions.create",
                    "demo.validate",
                ]
                assert [span["parent_span_id"] for span in body["spans"]] == [
                    None,
                    root["span_id"],
                    lookup["span_id"],
                    root["span_id"],
                    root["span_id"],
                ]
                assert [span["started_at"] for span in body["spans"]] == sorted(
                    span["started_at"] for span in body["spans"]
                )
                assert model["input"] == model["output"] == {"state": "masked"}
                assert (
                    lookup["status"] == read["status"] == model["status"] == "success"
                )
                status = "error" if trace.error_count else "success"
                assert root["status"] == validate["status"] == status

        first, retry, *later = ingested
        assert first[0] == retry[0]
        assert first[1] == retry[1] == 200
        assert first[2]["batch_id"] == retry[2]["batch_id"]
        assert retry[2]["duplicates"] == first[2]["accepted"] > 0
        assert first[2]["duplicates"] == retry[2]["accepted"] == 0
        assert sum(item[2]["accepted"] for item in [first, *later]) == 10
        for body, status, _ in [first, *later]:
            assert status == 200
            assert demo.PRIVATE_MARKER.encode() not in body
            for span in json.loads(body)["spans"]:
                if span["kind"] == "model":
                    assert span["input"]["value"][0]["content"] == "[masked]"
    finally:
        asyncio.run(engine.dispose())


def test_offline_demo_caller_continues_with_api_stopped(demo):
    with socket.socket() as port:
        # Reserve the address while leaving it without a listening API.
        port.bind(("127.0.0.1", 0))
        transport = demo.HttpTransport(
            f"http://127.0.0.1:{port.getsockname()[1]}", "synthetic-offline-key"
        )
        exporter = demo.BatchExporter(transport, config=demo.EXPORT_CONFIG)
        demo.init(exporter)

        async def caller():
            with pytest.raises(demo.DemoToolError):
                await demo.agent(fail=True)
            return await demo.agent()

        started = monotonic()
        try:
            assert asyncio.run(asyncio.wait_for(caller(), timeout=2)) == demo.REPLY
            assert monotonic() - started < 2
        finally:
            diagnostics = exporter.shutdown(timeout=8)
            demo.init()
        assert monotonic() - started < 10
        assert diagnostics.acked_spans == diagnostics.pending_spans == 0
        assert diagnostics.dropped_retry_exhausted == 10
        assert diagnostics.failed_network + diagnostics.failed_timeout == 10


def test_offline_demo_refuses_an_echoing_password_prompt(demo, monkeypatch):
    def echoing_prompt(_):
        warn("cannot control terminal echo", demo.GetPassWarning, stacklevel=2)
        pytest.fail("password input would be visible")

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: USERNAME)
    monkeypatch.setattr(demo, "getpass", echoing_prompt)
    with pytest.raises(SystemExit, match="hidden password input is required"):
        demo.main()
