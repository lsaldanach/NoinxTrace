"""Exercise the host key commands against a synthetic loopback API."""

import io
import json
import os
import stat
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch

import ingest_key

PROJECT = "10000000-0000-4000-8000-000000000001"
OTHER = "10000000-0000-4000-8000-000000000002"
PUBLIC_ID = "a" * 32
KEY = "_".join(("nxt", PUBLIC_ID, "b" * 64))
PASSWORD = "synthetic password marker"
COOKIE = "s" * 43
CSRF = "c" * 43
SESSION = "/v1/session"
ROUTE = f"/v1/projects/{PROJECT}/ingest-keys"
OTHER_ROUTE = f"/v1/projects/{OTHER}/ingest-keys"


class KeyCommandsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "output.key"
        self.requests = []
        self.memberships = [
            {"project_id": PROJECT, "name": "Synthetic project", "role": "admin"}
        ]
        self.create_status = 201
        self.create_headers = {}
        self.invalid_login_body = False
        self.expiry = None

        test = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def reply(self, status, payload=None, headers=None):
                body = b"" if payload is None else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                for name, value in (headers or {}).items():
                    for item in value if isinstance(value, list) else [value]:
                        self.send_header(name, item)
                self.end_headers()
                self.wfile.write(body)

            def handle_request(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                body = json.loads(body) if body else {}
                test.requests.append((self.command, self.path))
                if self.headers.get("Origin") != "http://127.0.0.1:3000":
                    return self.reply(403)
                if self.command == "POST" and self.path == SESSION:
                    if body != {"username": "synthetic", "password": PASSWORD}:
                        return self.reply(401)
                    session = {"csrf_token": CSRF, "memberships": test.memberships}
                    return self.reply(
                        200,
                        [] if test.invalid_login_body else session,
                        # Login sets the session cookie, then the device cookie.
                        {
                            "Set-Cookie": [
                                f"noinxtrace_session={COOKIE}; HttpOnly; Path=/",
                                "noinxtrace_device=synthetic; HttpOnly; Path=/",
                            ]
                        },
                    )
                if self.headers.get("Cookie") != f"noinxtrace_session={COOKIE}":
                    return self.reply(401)
                if self.command == "GET" and self.path == SESSION:
                    return self.reply(200, {"csrf_token": CSRF})
                if self.headers.get("X-CSRF-Token") != CSRF:
                    return self.reply(403)
                if self.command == "DELETE" and self.path == SESSION:
                    return self.reply(204)
                if self.path in (ROUTE, OTHER_ROUTE):
                    info = {
                        "public_id": PUBLIC_ID,
                        "created_at": "2026-01-01T00:00:00+00:00",
                        "expires_at": body.get(
                            "expires_at", "2026-01-08T00:00:00+00:00"
                        ),
                        # Deliberately included even in lists to test output allowlisting.
                        "key": KEY,
                    }
                    if self.command == "GET":
                        return self.reply(200, {"keys": [info]})
                    test.expiry = info["expires_at"]
                    if test.create_status != 201:
                        info = {"detail": KEY + PASSWORD}
                    return self.reply(test.create_status, info, test.create_headers)
                if (
                    self.command == "POST"
                    and self.path == f"{ROUTE}/{PUBLIC_ID}/revoke"
                ):
                    return self.reply(200, {"public_id": PUBLIC_ID})
                return self.reply(404)

            do_GET = do_POST = do_DELETE = handle_request

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(self.stop, server, thread)
        self.api_url = f"http://127.0.0.1:{server.server_port}"

    @staticmethod
    def stop(server, thread):
        server.shutdown()
        thread.join()
        server.server_close()

    def run_command(self, *args, terminal=True, answers=("synthetic",), url=None):
        out, err = io.StringIO(), io.StringIO()
        with (
            redirect_stdout(out),
            redirect_stderr(err),
            patch.object(ingest_key.sys.stdin, "isatty", return_value=terminal),
            patch.object(out, "isatty", return_value=terminal),
            patch.object(err, "isatty", return_value=terminal),
            patch("builtins.input", side_effect=answers),
            patch.object(ingest_key.getpass, "getpass", return_value=PASSWORD),
        ):
            result = ingest_key.main([*args, "--api-url", url or self.api_url])
        stdout, stderr = out.getvalue(), err.getvalue()
        for marker in (KEY, PASSWORD, COOKIE, CSRF):
            self.assertFalse(
                marker in stdout or marker in stderr, "credential in output"
            )
        return result, stdout, stderr

    def assert_logged_out(self):
        self.assertEqual(self.requests[-1], ("DELETE", SESSION))

    def test_create_default_file_and_expiry(self):
        default = self.path.parent / ".compose-secrets" / "ingest.key"
        with patch.object(ingest_key, "DEFAULT_OUTPUT", default):
            result, out, err = self.run_command("create")
        self.assertEqual((result, err), (0, ""))
        self.assertTrue(default.read_text(encoding="ascii").strip() == KEY)
        self.assertIn(str(default), out)
        self.assertIn(PROJECT, out)
        self.assertIn(PUBLIC_ID, out)
        self.assertIn(self.expiry, out)
        expected = datetime.now(timezone.utc) + timedelta(days=7)
        self.assertLess(
            abs(datetime.fromisoformat(self.expiry) - expected).total_seconds(), 5
        )
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(default.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(default.parent.stat().st_mode), 0o700)
        self.assertEqual(
            self.requests, [("POST", SESSION), ("POST", ROUTE), ("DELETE", SESSION)]
        )

    def test_create_with_custom_expiry(self):
        result, _, err = self.run_command(
            "create", "--days", "3", "--output", str(self.path)
        )
        self.assertEqual((result, err), (0, ""))
        expected = datetime.now(timezone.utc) + timedelta(days=3)
        self.assertLess(
            abs(datetime.fromisoformat(self.expiry) - expected).total_seconds(), 5
        )
        self.assert_logged_out()

    def test_no_admin(self):
        self.memberships[0]["role"] = "operator"
        result, _, err = self.run_command("create", "--output", str(self.path))
        self.assertEqual(result, 1)
        self.assertIn("does not administer", err)
        self.assertFalse(self.path.exists())
        self.assertEqual(self.requests, [("POST", SESSION), ("DELETE", SESSION)])

    def test_pick_project_without_printing_terminal_controls(self):
        self.memberships[0]["name"] = "Synthetic\x1b[2J\nproject\u202e"
        self.memberships.append(
            {"project_id": OTHER, "name": "Second", "role": "admin"}
        )
        result, out, err = self.run_command("list", answers=("synthetic", "2"))
        self.assertEqual((result, err), (0, ""))
        self.assertIn(r"Synthetic\x1b[2J\nproject\u202e", out)
        self.assertIn(PUBLIC_ID, out)
        self.assertEqual(self.requests[1], ("GET", OTHER_ROUTE))
        self.assert_logged_out()

    def test_select_by_name_and_uuid(self):
        self.memberships.append(
            {"project_id": OTHER, "name": "Second", "role": "admin"}
        )
        for selector in ("Second", OTHER):
            with self.subTest(selector=selector):
                result, _, err = self.run_command("list", "--project", selector)
                self.assertEqual((result, err), (0, ""))
                self.assertEqual(self.requests[-2], ("GET", OTHER_ROUTE))
                self.assert_logged_out()

    def test_invalid_url_fails_before_sign_in(self):
        for url in (
            "http://localhost",
            "http://192.0.2.1",
            "http://127.1",
            "http://fixture@127.0.0.1",
            self.api_url + "/",
            self.api_url + "?",
            self.api_url + "#",
        ):
            with self.subTest(url=url):
                result, _, err = self.run_command("create", url=url)
                self.assertEqual(result, 1)
                self.assertIn("literal loopback", err)
        self.assertFalse(self.requests)
        self.assertEqual(ingest_key.api_target("http://[::1]:8000"), ("::1", 8000))

    def test_noninteractive_fails_before_sign_in(self):
        result, _, err = self.run_command("list", terminal=False)
        self.assertEqual(result, 1)
        self.assertIn("interactive terminal", err)
        self.assertFalse(self.requests)

    def test_existing_file_is_preserved_without_issuing_key(self):
        self.path.write_text("existing", encoding="ascii")
        result, _, err = self.run_command("create", "--output", str(self.path))
        self.assertEqual(result, 1)
        self.assertIn("already exists", err)
        self.assertEqual(self.path.read_text(encoding="ascii"), "existing")
        self.assertEqual(self.requests, [("POST", SESSION), ("DELETE", SESSION)])

    def test_write_failure_revokes_and_removes_file(self):
        with patch.object(ingest_key.os, "fsync", side_effect=OSError(KEY + PASSWORD)):
            result, _, err = self.run_command("create", "--output", str(self.path))
        self.assertEqual(result, 1)
        self.assertIn("Revoked unsaved key", err)
        self.assertIn("Could not write", err)
        self.assertFalse(self.path.exists())
        self.assertEqual(
            self.requests,
            [
                ("POST", SESSION),
                ("POST", ROUTE),
                ("POST", f"{ROUTE}/{PUBLIC_ID}/revoke"),
                ("DELETE", SESSION),
            ],
        )

    def test_interrupted_revocation_still_names_the_key(self):
        request = ingest_key.LocalApi.request

        def interrupt(api, method, path, *args, **kwargs):
            if path.endswith("/revoke"):
                raise KeyboardInterrupt
            return request(api, method, path, *args, **kwargs)

        with (
            patch.object(ingest_key.os, "fsync", side_effect=OSError),
            patch.object(ingest_key.LocalApi, "request", interrupt),
        ):
            result, _, err = self.run_command("create", "--output", str(self.path))
        self.assertEqual(result, 1)
        self.assertIn(f"Could not confirm revocation of {PUBLIC_ID}", err)
        self.assertFalse(self.path.exists())

    def test_unknown_create_result_suggests_list_without_retry(self):
        self.create_status = 503
        result, _, err = self.run_command("create", "--output", str(self.path))
        self.assertEqual(result, 1)
        self.assertIn("outcome is unknown", err)
        self.assertIn("Run list", err)
        self.assertFalse(self.path.exists())
        self.assertEqual(
            self.requests, [("POST", SESSION), ("POST", ROUTE), ("DELETE", SESSION)]
        )

    def test_known_transient_failure_and_redirect_are_not_followed(self):
        for status, headers in (
            (503, {"Retry-After": "5"}),
            (307, {"Location": self.api_url + "/other"}),
        ):
            with self.subTest(status=status):
                self.requests.clear()
                self.create_status, self.create_headers = status, headers
                result, _, err = self.run_command("create", "--output", str(self.path))
                self.assertEqual(result, 1)
                self.assertIn(f"HTTP {status}", err)
                self.assertFalse(self.path.exists())
                self.assertEqual(
                    self.requests,
                    [("POST", SESSION), ("POST", ROUTE), ("DELETE", SESSION)],
                )

    def test_revoke_by_public_id(self):
        result, out, err = self.run_command("revoke", PUBLIC_ID)
        self.assertEqual((result, err), (0, ""))
        self.assertIn(f"Revoked {PUBLIC_ID}", out)
        self.assertEqual(self.requests[1], ("POST", f"{ROUTE}/{PUBLIC_ID}/revoke"))
        self.assert_logged_out()

    def test_malformed_login_body_recovers_csrf_to_log_out(self):
        self.invalid_login_body = True
        result, _, err = self.run_command("list")
        self.assertEqual(result, 1)
        self.assertIn("Expected a JSON object", err)
        self.assertEqual(
            self.requests, [("POST", SESSION), ("GET", SESSION), ("DELETE", SESSION)]
        )


if __name__ == "__main__":
    unittest.main()
