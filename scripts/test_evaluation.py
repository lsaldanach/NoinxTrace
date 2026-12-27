"""Exercise the host evaluation commands against a synthetic loopback API."""

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from unittest.mock import patch
from urllib.parse import urlsplit

import evaluation

PROJECT = "10000000-0000-4000-8000-000000000001"
DATASET = "20000000-0000-4000-8000-000000000001"
PASSWORD = "synthetic password marker"
COOKIE = "s" * 43
CSRF = "c" * 43
SESSION = "/v1/session"
DATASETS = "/v1/datasets"


class EvaluationCase(unittest.TestCase):
    """A stub API. ``replies`` overrides the answer to one method and path."""

    def setUp(self):
        self.requests = []
        self.bodies = []
        self.headers = []
        self.replies = {("POST", DATASETS): [(201, {"dataset_id": DATASET})]}
        test = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def reply(self, status, payload=None, headers=None):
                if status is None:
                    # Close without an answer, as a lost response does.
                    self.close_connection = True
                    return
                body = b"" if payload is None else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def handle_request(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                path = urlsplit(self.path).path
                test.requests.append((self.command, self.path))
                if self.headers.get("Origin") != "http://127.0.0.1:3000":
                    return self.reply(403)
                if self.command == "POST" and path == SESSION:
                    if json.loads(body)["password"] != PASSWORD:
                        return self.reply(401)
                    return self.reply(
                        200,
                        {"csrf_token": CSRF, "memberships": []},
                        {"Set-Cookie": f"noinxtrace_session={COOKIE}; HttpOnly"},
                    )
                if self.headers.get("Cookie") != f"noinxtrace_session={COOKIE}":
                    return self.reply(401)
                if self.command != "GET" and self.headers.get("X-CSRF-Token") != CSRF:
                    return self.reply(403)
                if self.command == "DELETE" and path == SESSION:
                    return self.reply(204)
                test.bodies.append(body)
                test.headers.append(self.headers)
                queued = test.replies.get((self.command, path))
                if not queued:
                    return self.reply(404)
                # The last reply repeats.
                status, *rest = queued.pop(0) if len(queued) > 1 else queued[0]
                return self.reply(status, *rest)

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

    def run_command(self, *args, terminal=True):
        out, err = io.StringIO(), io.StringIO()
        with (
            redirect_stdout(out),
            redirect_stderr(err),
            patch("sys.stdin.isatty", return_value=terminal),
            patch.object(out, "isatty", return_value=terminal),
            patch.object(err, "isatty", return_value=terminal),
            patch("builtins.input", return_value="synthetic"),
            patch("getpass.getpass", return_value=PASSWORD),
        ):
            result = evaluation.main([*args, "--api-url", self.api_url])
        stdout, stderr = out.getvalue(), err.getvalue()
        for marker in (PASSWORD, COOKIE, CSRF):
            self.assertFalse(
                marker in stdout or marker in stderr, "credential in output"
            )
        return result, stdout, stderr

    def assert_logged_out(self):
        self.assertEqual(self.requests[-1], ("DELETE", SESSION))


class DatasetTest(EvaluationCase):
    def create(self, **kwargs):
        return self.run_command(
            "create-dataset", "--project", PROJECT, "--name", "Synthetic", **kwargs
        )

    def test_create_dataset_prints_the_id_and_logs_out(self):
        self.assertEqual(self.create(), (0, f"Dataset: {DATASET}\n", ""))
        self.assertEqual(
            self.requests,
            [
                ("POST", SESSION),
                ("POST", f"{DATASETS}?project_id={PROJECT}"),
                ("DELETE", SESSION),
            ],
        )
        self.assertEqual(json.loads(self.bodies[0]), {"name": "Synthetic"})

    def test_local_errors_fail_before_sign_in(self):
        for args, message in (
            (("--project", "not-a-uuid"), "UUID"),
            (("--project", PROJECT.replace("-", "")), "UUID"),
        ):
            with self.subTest(args=args):
                result, _, err = self.run_command(
                    "create-dataset", "--name", "x", *args
                )
                self.assertEqual(result, 1)
                self.assertIn(message, err)
        result, _, err = self.create(terminal=False)
        self.assertEqual(result, 1)
        self.assertIn("interactive terminal", err)
        self.assertFalse(self.requests)

    def test_refusal_is_explained_and_logs_out(self):
        self.replies["POST", DATASETS] = [(404, {"code": "forbidden"})]
        result, _, err = self.create()
        self.assertEqual(result, 1)
        self.assertIn("HTTP 404", err)
        self.assertIn("operator or admin", err)
        self.assert_logged_out()

    def test_lost_or_failed_write_has_an_unknown_outcome(self):
        for reply in ((None,), (500,), (503,), (201, {"dataset_id": "\x1b[2J"})):
            with self.subTest(reply=reply):
                self.replies["POST", DATASETS] = [reply]
                result, out, err = self.create()
                expected = 1 if reply[0] == 201 else 50
                self.assertEqual(result, expected)
                self.assertNotIn("\x1b", out + err)
                self.assert_logged_out()

    def test_transient_refusal_is_not_unknown(self):
        self.replies["POST", DATASETS] = [(503, {}, {"Retry-After": "5"})]
        result, _, err = self.create()
        self.assertEqual(result, 1)
        self.assertNotIn("unknown", err)


if __name__ == "__main__":
    unittest.main()
