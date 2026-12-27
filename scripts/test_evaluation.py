"""Exercise the host evaluation commands against a synthetic loopback API."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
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
REVISION = "30000000-0000-4000-8000-000000000001"
REVISIONS = f"{DATASETS}/{DATASET}/revisions"
CASE_MARKER = "synthetic case marker"
EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "evaluation"
RUNS = "/v1/eval-runs"
RUN = "40000000-0000-4000-8000-000000000001"
BASELINE = "40000000-0000-4000-8000-000000000002"
RUN_PATH = f"{RUNS}/{RUN}"
RUN_FILE = {
    "candidate": {
        "label": "synthetic",
        "outputs": [{"position": 1, "output": CASE_MARKER}],
    },
    "evaluators": [{"version": 1, "kind": "exact_match"}],
}
REVISION_BODY = {
    "version": 1,
    "cases": [
        {
            "provenance": "synthetic",
            "input": CASE_MARKER,
            "expected_output": "caf\u00e9",
        }
    ],
}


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

    def file(self, content):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "input.json"
        if not isinstance(content, bytes):
            content = json.dumps(content).encode()
        path.write_bytes(content)
        return str(path)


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
                self.assertEqual(result, 50)
                self.assertIn("unknown", err)
                self.assertNotIn("\x1b", out + err)
                self.assert_logged_out()

    def test_transient_refusal_is_not_unknown(self):
        self.replies["POST", DATASETS] = [(503, {}, {"Retry-After": "5"})]
        result, _, err = self.create()
        self.assertEqual(result, 1)
        self.assertNotIn("unknown", err)


class RevisionTest(EvaluationCase):
    def setUp(self):
        super().setUp()
        self.replies["POST", REVISIONS] = [(201, {"revision_id": REVISION})]

    def add(self, path):
        return self.run_command(
            "add-revision",
            "--project",
            PROJECT,
            "--dataset",
            DATASET,
            "--file",
            path,
        )

    def test_add_revision_sends_the_file_without_a_byte_order_mark(self):
        content = json.dumps(REVISION_BODY, ensure_ascii=False).encode()
        result = self.add(self.file(b"\xef\xbb\xbf" + content))
        self.assertEqual(result, (0, f"Revision: {REVISION}\n", ""))
        self.assertEqual(self.bodies[0], content)
        self.assert_logged_out()

    def test_unusable_revision_id_has_an_unknown_outcome(self):
        self.replies["POST", REVISIONS] = [(201, {"revision_id": None})]
        result, _, err = self.add(self.file(REVISION_BODY))
        self.assertEqual(result, 50)
        self.assertIn("409", err)
        self.assert_logged_out()

    def test_bad_files_fail_before_sign_in(self):
        for content, message in (
            (b"{", "strict UTF-8 JSON"),
            (b'{"version": 1, "version": 2}', "strict UTF-8 JSON"),
            (b'{"version": NaN}', "strict UTF-8 JSON"),
            (b"\xff", "strict UTF-8 JSON"),
            (b"[" * 100_000, "strict UTF-8 JSON"),
            (b"[]", "one JSON object"),
            (b" " * (256 * 1024 + 1), "256 KiB"),
        ):
            with self.subTest(content=content[:30]):
                result, _, err = self.add(self.file(content))
                self.assertEqual(result, 1)
                self.assertIn(message, err)
        for path in (str(Path(__file__).parent), "does-not-exist.json"):
            with self.subTest(path=path):
                self.assertEqual(self.add(path)[0], 1)
        self.assertFalse(self.requests)

    def test_refusals_never_print_the_cases(self):
        path = self.file(REVISION_BODY)
        for status, message in ((400, "case fields"), (409, "higher version")):
            with self.subTest(status=status):
                self.replies["POST", REVISIONS] = [
                    (status, {"detail": CASE_MARKER + "\x1b"})
                ]
                result, out, err = self.add(path)
                self.assertEqual(result, 1)
                self.assertIn(message, err)
                self.assertNotIn(CASE_MARKER, out + err)
                self.assert_logged_out()

    def test_lost_response_explains_how_to_recover(self):
        self.replies["POST", REVISIONS] = [(None,)]
        result, _, err = self.add(self.file(REVISION_BODY))
        self.assertEqual(result, 50)
        self.assertIn("higher version", err)
        self.assert_logged_out()


class RunCase(EvaluationCase):
    def setUp(self):
        super().setUp()
        queued = {"eval_run_id": RUN, "state": "queued"}
        self.replies["POST", RUNS] = [(202, queued)]

    def submit(self, *extra, content=RUN_FILE):
        return self.run_command(
            "run",
            "--project",
            PROJECT,
            "--file",
            self.file(content),
            "--dataset",
            DATASET,
            "--revision",
            REVISION,
            *extra,
        )

    def sent_keys(self):
        return [item["Idempotency-Key"] for item in self.headers]


class SubmitTest(RunCase):
    def test_submits_the_file_with_the_ids_and_a_new_key(self):
        self.assertEqual(self.submit(), (0, f"Run: {RUN}\nState: queued\n", ""))
        self.assertEqual(
            json.loads(self.bodies[0]),
            {**RUN_FILE, "dataset_id": DATASET, "revision_id": REVISION},
        )
        self.submit("--baseline", BASELINE)
        self.assertEqual(json.loads(self.bodies[1])["baseline_run_id"], BASELINE)
        first, second = self.sent_keys()
        self.assertNotEqual(first, second)
        self.assertRegex(first, r"\A[0-9a-f]{32}\Z")
        self.assert_logged_out()

    def test_ids_may_come_from_the_file(self):
        content = {**RUN_FILE, "dataset_id": DATASET, "revision_id": REVISION}
        result, _, _ = self.run_command(
            "run", "--project", PROJECT, "--file", self.file(content)
        )
        self.assertEqual(result, 0)

    def test_missing_ids_and_bad_keys_fail_before_sign_in(self):
        result, _, err = self.run_command(
            "run", "--project", PROJECT, "--file", self.file(RUN_FILE)
        )
        self.assertEqual(result, 1)
        self.assertIn("--dataset", err)
        for extra in (("--baseline", "nope"), ("--idempotency-key", "a b\r\n: c")):
            with self.subTest(extra=extra):
                self.assertEqual(self.submit(*extra)[0], 1)
        self.assertFalse(self.requests)

    def test_lost_response_names_the_key_for_a_safe_retry(self):
        for reply in ((None,), (500,), (202, {"eval_run_id": "\x1b[2J"})):
            with self.subTest(reply=reply):
                self.headers.clear()
                self.replies["POST", RUNS] = [reply]
                result, out, err = self.submit()
                self.assertEqual(result, 50)
                self.assertIn("outcome is unknown", err)
                self.assertIn(f"--idempotency-key {self.sent_keys()[0]}", err)
                self.assertNotIn("\x1b", out + err)
                self.assert_logged_out()

    def test_retry_reuses_the_given_key(self):
        self.assertEqual(self.submit("--idempotency-key", "retry-key-1")[0], 0)
        self.assertEqual(self.sent_keys(), ["retry-key-1"])

    def test_conflict_lists_only_the_causes_that_apply(self):
        self.replies["POST", RUNS] = [(409, {"code": "forbidden"})]
        result, _, err = self.submit()
        self.assertEqual(result, 1)
        self.assertIn("job budget", err)
        self.assertNotIn("baseline", err)
        self.assertNotIn("idempotency", err)
        _, _, err = self.submit("--baseline", BASELINE, "--idempotency-key", "k" * 8)
        self.assertIn("baseline", err)
        self.assertIn("idempotency key", err)
        self.assertNotIn(CASE_MARKER, err)


def finished(outcome="passed", *cases, baseline=None, **changes):
    """A completed run whose cases are (outcome, regressed) pairs."""
    cases = cases or (("pass", False),)
    statuses = [status for status, _ in cases]
    return {
        "eval_run_id": RUN,
        "state": "completed",
        "outcome": outcome,
        "expected_cases": len(cases),
        "baseline_run_id": baseline,
        "baseline_failed_cases": None if baseline is None else 0,
        "counts": {
            **{name: statuses.count(name) for name in ("pass", "fail", "error")},
            "skipped": statuses.count("skipped"),
            "regressed": sum(worse for _, worse in cases),
        },
        "reasons": [] if outcome == "passed" else ["below_threshold"],
        "cases": [
            {"position": position, "outcome": status, "regressed": worse}
            for position, (status, worse) in enumerate(cases, 1)
        ],
        **changes,
    }


class WaitTest(RunCase):
    def setUp(self):
        super().setUp()
        self.clock = 0.0
        self.delays = []

        def sleep(seconds):
            self.delays.append(seconds)
            self.clock += seconds

        for name, replacement in (
            ("sleep", sleep),
            ("monotonic", lambda: self.clock),
        ):
            patcher = patch.object(evaluation.time, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def reply(self, *replies):
        self.replies["GET", RUN_PATH] = list(replies)

    def test_polls_with_bounded_backoff_until_passed(self):
        running = {"eval_run_id": RUN, "state": "running"}
        self.reply(*[(200, running)] * 6, (200, finished()))
        result, out, err = self.submit("--wait")
        self.assertEqual((result, err), (0, ""))
        self.assertEqual(
            out,
            f"Run: {RUN}\nState: completed\nOutcome: passed\n"
            "Cases: 1 passed, 0 failed, 0 errors, 0 skipped of 1\n"
            "Regressions: not compared (no baseline)\n",
        )
        self.assertEqual(self.delays, [0.5, 1, 2, 4, 5, 5, 5])
        self.assert_logged_out()

    def test_regressed_run_names_the_cases_and_exits_10(self):
        cases = (("pass", False), ("fail", True), ("skipped", False))
        self.reply((200, finished("regressed", *cases, baseline=BASELINE)))
        result, out, _ = self.submit("--wait", "--baseline", BASELINE)
        self.assertEqual(result, 10)
        self.assertIn("1 passed, 1 failed, 0 errors, 1 skipped of 3", out)
        self.assertIn(f"Regressions: 1 against baseline {BASELINE}", out)
        self.assertIn("Reasons: below_threshold", out)
        self.assertIn("Cases not passed: 2, 3", out)
        self.assertIn("Regressed cases: 2", out)

    def test_each_end_state_has_its_own_status(self):
        for state, status in (("error", 20), ("cancelled", 30)):
            with self.subTest(state=state):
                self.reply((200, {"eval_run_id": RUN, "state": state}))
                self.assertEqual(self.submit("--wait")[0], status)

    def test_gives_up_at_the_timeout_with_the_run_id(self):
        self.reply((200, {"eval_run_id": RUN, "state": "queued"}))
        result, out, err = self.submit("--wait", "--timeout", "3")
        self.assertEqual(result, 40)
        self.assertIn(f"Run: {RUN}\nState: queued", out)
        self.assertIn(f"show --project {PROJECT} --run {RUN}", err)
        self.assertEqual(sum(self.delays), 3)
        self.assert_logged_out()

    def test_keeps_polling_through_transient_errors(self):
        self.reply((503,), (429,), (None,), (200, finished()))
        self.assertEqual(self.submit("--wait")[0], 0)

    def test_lost_access_stops_the_wait(self):
        self.reply((404,))
        result, out, err = self.submit("--wait")
        self.assertEqual(result, 1)
        self.assertIn(RUN, out)
        self.assertIn("HTTP 404", err)
        self.assert_logged_out()

    def test_interrupt_leaves_the_run_pending(self):
        with patch.object(evaluation.time, "sleep", side_effect=KeyboardInterrupt):
            result, _, err = self.submit("--wait")
        self.assertEqual(result, 40)
        self.assertIn("run continues", err)
        self.assert_logged_out()

    def test_unexpected_values_are_never_printed(self):
        control = "\x1b]0;synthetic\x07"
        for changes in (
            {"outcome": control},
            {"reasons": [control]},
            {"counts": {"pass": control}},
            {"cases": [{"position": control, "outcome": "fail"}]},
            {"baseline_run_id": control},
        ):
            with self.subTest(changes=changes):
                self.reply((200, finished(**changes)))
                result, out, err = self.submit("--wait")
                self.assertEqual(result, 1)
                self.assertNotIn("\x1b", out + err)

    def test_timeout_is_bounded(self):
        for value in ("0", "3601", "-1", "1.5"):
            with self.subTest(value=value), self.assertRaises(SystemExit) as raised:
                self.submit("--wait", "--timeout", value)
            self.assertEqual(raised.exception.code, 2)
        self.assertFalse(self.requests)


class ShowTest(EvaluationCase):
    def show(self, run=RUN):
        return self.run_command("show", "--project", PROJECT, "--run", run)

    def test_show_prints_the_summary_and_exits_by_result(self):
        for reply, status, text in (
            (finished(), 0, "Outcome: passed"),
            (finished("regressed", ("fail", False)), 10, "Cases not passed: 1"),
            ({"eval_run_id": RUN, "state": "running"}, 40, "State: running"),
        ):
            with self.subTest(status=status):
                self.replies["GET", RUN_PATH] = [(200, reply)]
                result, out, _ = self.show()
                self.assertEqual(result, status)
                self.assertIn(f"Run: {RUN}\n", out)
                self.assertIn(text, out)
                self.assert_logged_out()

    def test_show_rejects_an_unknown_or_another_run(self):
        result, _, err = self.show()
        self.assertEqual(result, 1)
        self.assertIn("not found", err)
        self.replies["GET", RUN_PATH] = [(200, finished(eval_run_id=BASELINE))]
        self.assertEqual(self.show()[0], 1)
        self.requests.clear()
        self.assertEqual(self.show("../session")[0], 1)
        self.assertFalse(self.requests)

    def test_failed_logout_is_reported(self):
        self.replies["GET", RUN_PATH] = [(200, finished())]
        request = evaluation.LocalApi.request

        def fail_logout(api, method, *args, **kwargs):
            if method == "DELETE":
                raise evaluation.CommandError("synthetic")
            return request(api, method, *args, **kwargs)

        with patch.object(evaluation.LocalApi, "request", fail_logout):
            result, _, err = self.show()
        self.assertEqual(result, 1)
        self.assertIn("logout", err)


class ExampleTest(RunCase):
    def test_the_command_accepts_the_shipped_example(self):
        self.replies["POST", REVISIONS] = [(201, {"revision_id": REVISION})]
        ids = ("--project", PROJECT, "--dataset", DATASET)
        result, _, err = self.run_command(
            "add-revision", *ids, "--file", str(EXAMPLES / "cases.json")
        )
        self.assertEqual((result, err), (0, ""))
        result, _, err = self.run_command(
            "run", *ids, "--revision", REVISION, "--file", str(EXAMPLES / "run.json")
        )
        self.assertEqual((result, err), (0, ""))


if __name__ == "__main__":
    unittest.main()
