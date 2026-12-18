"""Offline tests for the coordinator status command."""

import io
import json
import subprocess
import unittest
from contextlib import redirect_stderr, redirect_stdout

import status


REPO = "sample/project"
SHA = "a" * 40
NEW_SHA = "b" * 40
AUTH = ("gh", "auth", "status", "--hostname", "github.com")
TRAILERS = ("git", "interpret-trailers", "--parse", "--no-divider")
PENDING = {"name": "tests", "status": "in_progress", "conclusion": None}
SUCCESS = {"name": "tests", "status": "completed", "conclusion": "success"}
FAILURE = {"name": "lint", "status": "completed", "conclusion": "failure"}


def checks_command(sha):
    return ("gh", "api", f"repos/{REPO}/commits/{sha}/check-runs?per_page=100", "--hostname",
            "github.com", "--paginate", "--slurp")


class FakeRunner:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def __call__(self, args, **kwargs):
        if not isinstance(args, list) or kwargs.get("shell") or not kwargs["capture_output"]:
            raise AssertionError("expected an argument list and captured subprocess output")
        self.calls.append((args, kwargs))
        response = self.responses[tuple(args)]
        if callable(response):
            response = response(**kwargs)
        if isinstance(response, Exception):
            raise response
        if isinstance(response, subprocess.CompletedProcess):
            return response
        return subprocess.CompletedProcess(args, 0,
                                           response if isinstance(response, str) else json.dumps(response))


class FakeClock:
    def __init__(self):
        self.now = 0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def invoke(argv, runner, clock=None):
    clock = clock or FakeClock()
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        code = status.main(argv, runner, clock.monotonic, clock.sleep)
    return code, stdout.getvalue(), stderr.getvalue()


class CheckTests(unittest.TestCase):
    def test_mixed_checks_and_legacy_statuses(self):
        result = status.summarize_checks([
            SUCCESS, PENDING, FAILURE,
            {"name": "optional", "status": "COMPLETED", "conclusion": "SKIPPED"},
            {"name": "advisory", "status": "completed", "conclusion": "neutral"},
            {"name": "build", "status": "completed", "conclusion": "cancelled"},
            {"context": "legacy test", "state": "SUCCESS"},
            {"context": "legacy queue", "state": "EXPECTED"},
            {"context": "legacy lint", "state": "ERROR"},
        ])
        self.assertEqual(result, {"passed": 4, "failed": 3, "pending": 2,
                                  "failing_names": ["lint", "build", "legacy lint"]})
        self.assertEqual(status.check_text(result), "4 passed, 3 failed, 2 pending")
        self.assertEqual(status.check_text(status.summarize_checks([])), "no checks")

    def test_checks_with_conclusions_are_finished_even_if_in_progress(self):
        result = status.summarize_checks([
            dict(SUCCESS, status="in_progress"),
            dict(FAILURE, status="in_progress"),
            PENDING,
        ])
        self.assertEqual(result, {"passed": 1, "failed": 1, "pending": 1,
                                  "failing_names": ["lint"]})

    def test_trailers_are_case_insensitive_and_body_mentions_are_ignored(self):
        body = "Subject\n\nCo-authored-by: sample text\ncontinues the body"
        trailer = "Subject\n\nReviewed-by: Sample\ncO-aUtHoReD-bY: Sample\n"
        parsed = {body: "", trailer: "Reviewed-by: Sample\ncO-aUtHoReD-bY: Sample\n"}
        runner = FakeRunner({TRAILERS: lambda **kwargs: parsed[kwargs["input"]]})
        client = status.Client(runner)
        self.assertFalse(status.has_co_author(client, "Subject mentions Co-authored-by: inline"))
        self.assertFalse(status.has_co_author(client, body))
        self.assertTrue(status.has_co_author(client, trailer))
        self.assertEqual(len(runner.calls), 2)


class WaitTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()

    def wait(self, *polls, target="17", timeout=1800):
        pages = iter(polls)
        runner = FakeRunner({
            AUTH: "",
            ("gh", "pr", "view", "17", "--repo", REPO, "--json", "headRefOid"): {"headRefOid": SHA},
            ("gh", "api", f"repos/{REPO}/git/ref/heads/feature%2Fstatus", "--hostname",
             "github.com"): {"object": {"sha": SHA}},
            checks_command(SHA): lambda **_: [{"check_runs": next(pages)}],
        })
        result = invoke(["--repo", REPO, "--wait", target, "--timeout", str(timeout)], runner, self.clock)
        return result, runner

    def test_wait_passes_after_pending_pr_checks(self):
        result, runner = self.wait([PENDING], [SUCCESS])
        self.assertEqual(result, (0, "PASS\n", ""))
        self.assertEqual(self.clock.sleeps, [30])
        self.assertEqual(len(runner.calls), 5)

    def test_wait_passes_on_in_progress_check_with_success_conclusion(self):
        result, _ = self.wait([dict(SUCCESS, status="in_progress")], timeout=10)
        self.assertEqual(result, (0, "PASS\n", ""))
        self.assertEqual(self.clock.sleeps, [])

    def test_wait_names_failing_branch_checks_after_all_complete(self):
        result, _ = self.wait([PENDING, FAILURE], [SUCCESS, FAILURE], target="feature/status")
        self.assertEqual(result, (1, "FAIL: lint\n", ""))
        self.assertEqual(self.clock.sleeps, [30])

    def test_wait_times_out_and_caps_sleep_and_subprocess_deadline(self):
        result, runner = self.wait([PENDING], [PENDING], timeout=35)
        self.assertEqual(result, (3, "TIMEOUT\n", ""))
        self.assertEqual(self.clock.sleeps, [30, 5])
        self.assertEqual([kwargs["timeout"] for _, kwargs in runner.calls[1:]], [35, 35, 5, 5])

    def test_wait_restarts_empty_poll_count_on_head_change(self):
        heads = iter([SHA, SHA, NEW_SHA, NEW_SHA, NEW_SHA])
        runner = FakeRunner({
            AUTH: "",
            ("gh", "pr", "view", "17", "--repo", REPO, "--json", "headRefOid"):
                lambda **_: {"headRefOid": next(heads)},
            checks_command(SHA): [{"check_runs": []}],
            checks_command(NEW_SHA): [{"check_runs": []}],
        })
        result = invoke(["--repo", REPO, "--wait", "17", "--interval", "10"], runner, self.clock)
        self.assertEqual(result, (0, "no checks\n", ""))
        self.assertEqual(self.clock.sleeps, [10, 10, 10, 10])

    def test_wait_checks_every_page(self):
        runner = FakeRunner({
            AUTH: "",
            ("gh", "pr", "view", "17", "--repo", REPO, "--json", "headRefOid"): {"headRefOid": SHA},
            checks_command(SHA): [{"check_runs": [SUCCESS]}, {"check_runs": [FAILURE]}],
        })
        self.assertEqual(invoke(["--repo", REPO, "--wait", "17"], runner), (1, "FAIL: lint\n", ""))

    def test_wait_subprocess_timeout_uses_wait_exit_code(self):
        runner = FakeRunner({
            AUTH: "",
            ("gh", "pr", "view", "17", "--repo", REPO, "--json", "headRefOid"):
                subprocess.TimeoutExpired("gh", 10),
        })
        self.assertEqual(invoke(["--repo", REPO, "--wait", "17", "--timeout", "10"], runner),
                         (3, "TIMEOUT\n", ""))

    def test_wait_rejects_interval_below_ten(self):
        runner = FakeRunner({})
        with self.assertRaises(SystemExit) as error, redirect_stderr(io.StringIO()) as stderr:
            status.main(["--wait", "17", "--interval", "9"], runner)
        self.assertEqual(error.exception.code, 2)
        self.assertIn("--interval must be at least 10", stderr.getvalue())
        self.assertEqual(runner.calls, [])


class ReportTests(unittest.TestCase):
    def make_runner(self, trailer=True):
        title = "Example " * 12
        commit_message = "Subject\n\nCo-authored-by: Sample\n" if trailer else "Subject\n"
        fields = [SHA, SHA[:7], "Synthetic subject", commit_message]
        for index in range(1, 6):
            oid = f"{index:040x}"
            fields += [oid, oid[:7], f"Earlier commit {index}", "Earlier message\n"]
        remote = "refs/remotes/origin/feature/status"
        worktrees = (f"worktree tree-one\0HEAD {SHA}\0branch refs/heads/feature/status\0\0"
                     f"worktree tree-two\0HEAD {NEW_SHA}\0branch refs/heads/topic\0\0"
                     f"worktree tree-three\0HEAD {SHA}\0detached\0\0")

        def commit_page(oid, message):
            nodes = [{"commit": {"oid": oid, "message": message}}]
            return {"data": {"repository": {"pullRequest": {"commits": {"nodes": nodes}}}}}

        return FakeRunner({
            AUTH: "",
            ("gh", "repo", "view", "--json", "nameWithOwner"): {"nameWithOwner": REPO},
            ("git", "symbolic-ref", "--quiet", "HEAD"): "refs/heads/feature/status\n",
            ("git", "worktree", "list", "--porcelain", "-z"): worktrees,
            ("git", "rev-parse", "--verify", "--quiet", remote): SHA,
            ("git", "rev-parse", "--verify", "--quiet", "refs/remotes/origin/topic"):
                subprocess.CompletedProcess([], 1, "", ""),
            ("git", "rev-list", "--left-right", "--count", f"refs/heads/feature/status...{remote}"):
                "2\t1\n",
            ("git", "rev-list", "--left-right", "--count", f"refs/heads/topic...{status.ORIGIN_MAIN}"):
                "3\t4\n",
            ("git", "--no-optional-locks", "status", "--porcelain=v1", "-z", "--untracked-files=all"):
                "R  new-name\0old-name\0?? sample.txt\0 M edited.txt\0",
            ("git", "log", "-n", "50", "-z", "--no-show-signature", "--no-notes", "--no-color",
             "--format=format:%H%x00%h%x00%s%x00%B", status.ORIGIN_MAIN, "--"): "\0".join(fields),
            TRAILERS: "Co-authored-by: Sample\n",
            checks_command(SHA): [{"check_runs": [SUCCESS, PENDING]}],
            ("gh", "pr", "list", "--repo", REPO, "--state", "open", "--limit", status.LIST_LIMIT,
             "--json", "number,title,headRefName,isDraft,statusCheckRollup,mergeable"):
                [{"number": 17, "title": title, "headRefName": "feature/status", "isDraft": True,
                  "statusCheckRollup": [FAILURE], "mergeable": "CONFLICTING"}],
            ("gh", "api", "graphql", "--hostname", "github.com", "--paginate", "--slurp",
             "-f", f"query={status.PR_COMMITS}", "-f", "owner=sample", "-f", "name=project", "-F",
             "number=17"): [commit_page(SHA, "Normal subject"), commit_page(NEW_SHA, commit_message)],
            ("gh", "issue", "list", "--repo", REPO, "--state", "open", "--label", "status:ready",
             "--limit", status.LIST_LIMIT, "--json", "number,title"):
                [{"number": 5, "title": "Ready example"}],
            ("gh", "issue", "list", "--repo", REPO, "--state", "open", "--label", "status:blocked",
             "--limit", status.LIST_LIMIT, "--json", "number,title"):
                [{"number": 6, "title": "Blocked example"}],
        })

    def test_report_text_shows_local_main_prs_issues_and_policy(self):
        code, output, errors = invoke([], self.make_runner())
        self.assertEqual((code, errors), (0, ""))
        for expected in (
            "feature/status | 2 ahead, 1 behind origin/feature/status | 3 uncommitted files",
            "feature/status | ahead 2 vs origin/feature/status", "topic | ahead 3 vs origin/main",
            "(detached at aaaaaaa) | ahead n/a",
            "main (origin/main): 1 passed, 0 failed, 1 pending", "aaaaaaa Synthetic subject",
            "Earlier commit 4", "#17 feature/status | Example", "draft: yes | CONFLICTING",
            "0 passed, 1 failed, 0 pending", "1 status:ready, 1 status:blocked", "#5 Ready example",
            f"origin/main {SHA}", f"PR #17 {NEW_SHA}",
        ):
            self.assertIn(expected, output)
        self.assertNotIn("Earlier commit 5", output)
        self.assertNotIn("Co-authored-by: Sample", output)
        self.assertLessEqual(len(output.splitlines()), 40)

    def test_report_json_and_strict_mode(self):
        code, output, errors = invoke(["--json", "--strict"], self.make_runner())
        self.assertEqual((code, errors), (2, ""))
        report = json.loads(output)
        self.assertEqual(report["repo"], REPO)
        self.assertEqual(len(report["main"]["commits"]), 5)
        self.assertEqual(len(report["pull_requests"][0]["title"]), 60)
        self.assertTrue(report["pull_requests"][0]["title"].endswith("..."))
        self.assertEqual(report["co_author_trailers"], [
            {"ref": "origin/main", "sha": SHA}, {"ref": "PR #17", "sha": NEW_SHA},
        ])
        code, output, errors = invoke(["--strict", "--json"], self.make_runner(trailer=False))
        self.assertEqual((code, errors), (0, ""))
        self.assertEqual(json.loads(output)["co_author_trailers"], [])

    def test_large_report_caps_text_and_keeps_full_json_data(self):
        _, output, _ = invoke(["--json"], self.make_runner())
        report = json.loads(output)
        report["local"]["worktrees"] *= 10
        report["pull_requests"] *= 10
        report["issues"]["ready_issues"] *= 10
        report["co_author_trailers"] *= 10
        report["issues"]["ready_issues"][0]["title"] = "Title\nwith\x1b[31m controls"
        plain = status.format_report(report)
        self.assertLessEqual(len(plain.splitlines()), 40)
        self.assertEqual(plain.count("(use --json)"), 4)
        self.assertIn("Title with [31m controls", plain)
        self.assertEqual(len(report["co_author_trailers"]), 20)

    def test_missing_gh_and_auth_errors_are_single_line_and_hide_cli_output(self):
        missing = FakeRunner({AUTH: FileNotFoundError("private diagnostics")})
        self.assertEqual(invoke([], missing), (1, "", "error: gh is not installed or is not on PATH\n"))
        auth = FakeRunner({AUTH: subprocess.CompletedProcess([], 1, "private", "private diagnostics")})
        self.assertEqual(invoke([], auth),
                         (1, "", "error: gh is not authenticated on github.com (check gh auth status)\n"))


if __name__ == "__main__":
    unittest.main()
