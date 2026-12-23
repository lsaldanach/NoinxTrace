"""Deterministic checks of the foreign key plan measurement. Standard library only."""

import unittest

from benchmarks import fk_plan


class PerSpanTest(unittest.TestCase):
    def test_reports_the_reads_of_the_interval_per_inserted_span(self):
        before = {"pk_spans": 10, "ix_spans_project_trace_parent": 100}
        after = {"pk_spans": 30, "ix_spans_project_trace_parent": 1100, "new": 5}
        self.assertEqual(
            fk_plan.per_span(before, after, 10),
            {"ix_spans_project_trace_parent": 100.0, "new": 0.5, "pk_spans": 2.0},
        )

    def test_leaves_out_what_read_nothing_in_the_interval(self):
        self.assertEqual(fk_plan.per_span({"a": 7}, {"a": 7, "b": 0}, 1), {})

    def test_refuses_an_interval_without_spans(self):
        with self.assertRaises(ValueError):
            fk_plan.per_span({}, {}, 0)


class ScenarioTest(unittest.TestCase):
    def test_names_are_unique_across_groups(self):
        self.assertEqual(len(fk_plan.SCENARIOS), len(set(fk_plan.SCENARIOS)))

    def test_counts_sequential_scans_too(self):
        # A sequential scan reads no index entry and would otherwise look fixed.
        self.assertIn("seq_tup_read", fk_plan.READ_STATS)


if __name__ == "__main__":
    unittest.main()
