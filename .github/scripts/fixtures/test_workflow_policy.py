"""Exercise the workflow policy without loading or executing workflow jobs."""

import runpy
import unittest
from pathlib import Path


FIXTURES = Path(__file__).parent
check_workflow = runpy.run_path(str(FIXTURES.parent / "check_workflows.py"))["check_workflow"]


class WorkflowPolicyTests(unittest.TestCase):
    def test_fixtures_have_one_finding_each(self):
        expected = {
            "forbidden-trigger.yml": (3, "pull_request_target is forbidden"),
            "missing-permissions.yml": (1, "missing permissions block"),
            "unpinned-action.yml": (8, "uses must pin a full commit SHA with a version comment"),
        }
        for filename, finding in expected.items():
            with self.subTest(filename=filename):
                self.assertEqual(check_workflow((FIXTURES / filename).read_text()), [finding])

    def test_action_pin_requires_a_version_comment(self):
        source = (FIXTURES / "unpinned-action.yml").read_text()
        action = "example/check@" + "a" * 40
        self.assertEqual(check_workflow(source.replace("example/check@v1 # v1.0.0", action)), [
            (8, "uses must pin a full commit SHA with a version comment"),
        ])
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
                findings = check_workflow(source.replace("on:\n  pull_request_target:", trigger))
                self.assertEqual([message for _, message in findings], ["pull_request_target is forbidden"])

    def test_each_job_needs_effective_permissions(self):
        source = (FIXTURES / "missing-permissions.yml").read_text() + "  other:\n    permissions: {}\n"
        self.assertEqual(check_workflow(source), [(4, "job must declare or inherit a permissions block")])
        self.assertEqual(check_workflow(source.replace("jobs:", "permissions: {}\njobs:")), [])

    def test_treats_run_block_as_text(self):
        source = (FIXTURES / "missing-permissions.yml").read_text().replace("jobs:", "permissions: {}\njobs:")
        source = source.replace("run: python --version", "run: |\n          uses: example/check@v1")
        self.assertEqual(check_workflow(source), [])

    def test_checks_job_level_reusable_workflow_references(self):
        source = (FIXTURES / "unpinned-action.yml").read_text().split("    runs-on:")[0]
        source += '    "Uses": example/check/.github/workflows/test.yml@main # v1.0.0\n'
        self.assertEqual(check_workflow(source), [(6, "uses must pin a full commit SHA with a version comment")])

    def test_rejects_unsupported_policy_mappings(self):
        source = (FIXTURES / "forbidden-trigger.yml").read_text()
        source = source.replace("on:\n  pull_request_target:", "on: {pull_request_target: {}}")
        self.assertEqual(check_workflow(source), [(2, "expected an event name or inline event list")])
