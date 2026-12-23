"""Exercise the workflow policy without loading or executing workflow jobs."""

import contextlib
import io
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

FIXTURES = Path(__file__).parent
checker = runpy.run_path(str(FIXTURES.parent / "check_workflows.py"))
check_workflow = checker["check_workflow"]


class WorkflowPolicyTests(unittest.TestCase):
    def test_fixtures_have_one_finding_each(self):
        expected = {
            "forbidden-trigger.yml": (3, "pull_request_target is forbidden"),
            "missing-permissions.yml": (1, "missing permissions block"),
            "unpinned-action.yml": (
                8,
                "uses must pin a full commit SHA with a version comment",
            ),
        }
        for filename, finding in expected.items():
            with self.subTest(filename=filename):
                self.assertEqual(
                    check_workflow((FIXTURES / filename).read_text()), [finding]
                )

    def test_action_pin_requires_a_version_comment(self):
        source = (FIXTURES / "unpinned-action.yml").read_text()
        action = "example/check@" + "a" * 40
        self.assertEqual(
            check_workflow(source.replace("example/check@v1 # v1.0.0", action)),
            [
                (8, "uses must pin a full commit SHA with a version comment"),
            ],
        )
        self.assertEqual(check_workflow(source.replace("example/check@v1", action)), [])

    def test_events_accept_scalar_sequence_and_flow_list(self):
        source = (FIXTURES / "forbidden-trigger.yml").read_text()
        for trigger in (
            "on: 'pull_request_target'",
            "'on':\n  - pull_request_target",
            'on: [push, "pull_request_target"]',
            "'ON': PULL_REQUEST_TARGET",
        ):
            with self.subTest(trigger=trigger):
                findings = check_workflow(
                    source.replace("on:\n  pull_request_target:", trigger)
                )
                self.assertEqual(
                    [message for _, message in findings],
                    ["pull_request_target is forbidden"],
                )

    def test_each_job_needs_effective_permissions(self):
        source = (
            FIXTURES / "missing-permissions.yml"
        ).read_text() + "  other:\n    permissions: {}\n"
        self.assertEqual(
            check_workflow(source),
            [(4, "job must declare or inherit a permissions block")],
        )
        self.assertEqual(
            check_workflow(source.replace("jobs:", "permissions: {}\njobs:")), []
        )

    def test_workflow_run_is_forbidden_in_all_supported_event_forms(self):
        source = (FIXTURES / "forbidden-trigger.yml").read_text()
        for trigger in (
            "on:\n  workflow_run:",
            "on: workflow_run",
            "on:\n  - workflow_run",
            'on: [push, "workflow_run"]',
        ):
            with self.subTest(trigger=trigger):
                findings = check_workflow(
                    source.replace("on:\n  pull_request_target:", trigger)
                )
                self.assertEqual(
                    [message for _, message in findings], ["workflow_run is forbidden"]
                )

    def test_write_permissions_are_job_level_only(self):
        source = (FIXTURES / "missing-permissions.yml").read_text()
        workflow = source.replace("jobs:", "permissions:\n  contents: write\njobs:")
        self.assertEqual(
            check_workflow(workflow),
            [(4, "write permissions must be declared at job level")],
        )
        job = source.replace(
            "  check:", "  check:\n    permissions:\n      contents: write"
        )
        self.assertNotEqual(job, source)
        self.assertEqual(check_workflow(job), [])

    def test_cli_rejects_unusual_line_separators_in_raw_files(self):
        source = (
            (FIXTURES / "missing-permissions.yml")
            .read_text()
            .replace("jobs:", "permissions: {}\njobs:")
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "check.yml"
            for separator in ("\r", "\x85", "\u2028", "\u2029", "\r\n"):
                with self.subTest(separator=separator):
                    # Put the separator in a comment so the YAML shape is otherwise accepted.
                    path.write_bytes(
                        (f"# fixture{separator}# comment\n" + source).encode("utf-8")
                    )
                    with (
                        patch.object(sys, "argv", ["check_workflows.py", directory]),
                        contextlib.redirect_stdout(io.StringIO()),
                        contextlib.redirect_stderr(io.StringIO()) as errors,
                    ):
                        self.assertEqual(checker["main"](), int(separator != "\r\n"))
                    if separator != "\r\n":
                        self.assertIn(
                            ":1: unsupported line separator", errors.getvalue()
                        )

    def test_treats_run_block_as_text(self):
        source = (
            (FIXTURES / "missing-permissions.yml")
            .read_text()
            .replace("jobs:", "permissions: {}\njobs:")
        )
        source = source.replace(
            "run: python --version", "run: |\n          uses: example/check@v1"
        )
        self.assertEqual(check_workflow(source), [])

    def test_checks_job_level_reusable_workflow_references(self):
        source = (FIXTURES / "unpinned-action.yml").read_text().split("    runs-on:")[0]
        source += '    "Uses": example/check/.github/workflows/test.yml@main # v1.0.0\n'
        self.assertEqual(
            check_workflow(source),
            [(6, "uses must pin a full commit SHA with a version comment")],
        )

    def test_rejects_unsupported_policy_mappings(self):
        source = (FIXTURES / "forbidden-trigger.yml").read_text()
        source = source.replace(
            "on:\n  pull_request_target:", "on: {pull_request_target: {}}"
        )
        self.assertEqual(
            check_workflow(source), [(2, "expected an event name or inline event list")]
        )
