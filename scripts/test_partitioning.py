"""Deterministic checks of the partitioning experiment. Standard library only."""

import unittest
from datetime import timedelta
from itertools import pairwise

from benchmarks.partitioning import generator, report, runner, schema


class GeneratorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.spans = generator.spans(2000, 10)

    def test_same_seed_same_spans(self):
        self.assertEqual(self.spans, generator.spans(2000, 10))
        self.assertNotEqual(self.spans, generator.spans(2000, 10, seed=1))

    def test_range_order_and_ids(self):
        self.assertEqual(len(self.spans), 2000)
        self.assertEqual(len({s.span_id for s in self.spans}), 2000)
        first, end = generator.day_start(0, 10), generator.END
        self.assertTrue(all(first <= s.started_at < end for s in self.spans))
        self.assertEqual(self.spans, sorted(self.spans, key=lambda s: s.arrival))
        starts = [s.started_at for s in self.spans]
        self.assertNotEqual(starts, sorted(starts))

    def test_project_and_time_skew(self):
        projects = generator.project_ids()
        counts = [sum(s.project_id == p for s in self.spans) for p in projects]
        self.assertGreater(counts[0], 3 * counts[-1])
        middle = generator.day_start(5, 10)
        newer = sum(s.started_at >= middle for s in self.spans)
        self.assertGreater(newer, len(self.spans) - newer)

    def test_batches_keep_one_project_and_every_span(self):
        batches = generator.batches(self.spans, 100)
        self.assertEqual(sum(map(len, batches)), 2000)
        self.assertTrue(all(len({s.project_id for s in b}) == 1 for b in batches))


class SchemaTest(unittest.TestCase):
    def test_layouts(self):
        current, single, brin, ranged = (schema.ddl(v, 3) for v in schema.VARIANTS)
        self.assertIn("uq_spans_project_id_span_id", current)
        self.assertIn("ix_spans_project_time", current)
        # One change apart, so the two can be compared.
        self.assertEqual(
            [line for line in current.splitlines() if "uq_spans" not in line],
            single.splitlines(),
        )
        self.assertIn("USING brin (started_at)", brin)
        self.assertNotIn("ix_spans_project_time", brin)
        self.assertNotIn("PARTITION", current + brin)
        self.assertEqual(ranged.count("PARTITION OF spans"), 3)
        self.assertIn("REFERENCES span_keys", ranged)
        with self.assertRaises(ValueError):
            schema.ddl("other", 3)


class RunnerTest(unittest.TestCase):
    def test_database_url_is_loopback_only(self):
        self.assertEqual(
            runner.database_url("postgresql+asyncpg://u:p@127.0.0.1:5/a", "b"),
            "postgresql://u:p@127.0.0.1:5/b",
        )
        for url in (
            "postgresql://u:p@db.example.com/a",
            "postgresql://u:p@localhost/a",
            "postgresql://u:p@127.0.0.1/a?host=example.com",
            "http://127.0.0.1/a",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                runner.database_url(url, "b")

    def test_order_is_balanced(self):
        orders = [runner.order(repetition) for repetition in range(4)]
        for position in range(4):
            self.assertEqual({o[position] for o in orders}, set(schema.VARIANTS))
        follows = {pair for o in orders for pair in pairwise(o)}
        self.assertEqual(len(follows), 12)

    def test_analyze_follows_the_default_threshold(self):
        spans = generator.spans(200, 10)
        statistics = runner.Statistics("brin", 10)
        statistics.add(spans[:50])
        self.assertNotIn("spans", statistics.due())
        statistics.add(spans[50:51])
        self.assertIn("spans", statistics.due())
        statistics.analyzed["spans"] = 1000
        statistics.pending["spans"] = 150
        self.assertNotIn("spans", statistics.due())
        ranged = runner.Statistics("range", 10)
        ranged.add(spans)
        self.assertNotIn("spans", ranged.due())
        self.assertIn("span_keys", ranged.due())

    def test_reads_per_span_limit(self):
        reads = {"pk": {"scans": 9, "read": 90}, "bad": {"scans": 9, "read": 5000}}
        self.assertEqual(runner.excessive_reads(reads, 10), {"bad": 500.0})

    def test_read_plan_is_fixed_and_avoids_expired_days(self):
        spans = generator.spans(500, 10)
        plan = runner.read_plan(spans, 10, 4, 20)
        self.assertEqual(plan, runner.read_plan(spans, 10, 4, 20))
        keep = generator.day_start(4, 10)
        for _, start, end in plan["range_day_totals"]:
            self.assertGreaterEqual(start, keep)
            self.assertEqual(end - start, timedelta(days=1))

    def test_plan_shape_counts_scanned_partitions(self):
        explain = [
            {
                "Plan": {
                    "Node Type": "Append",
                    "Plans": [
                        {
                            "Node Type": "Seq Scan",
                            "Relation Name": "spans_d01",
                            "Actual Loops": 1,
                        },
                        {
                            "Node Type": "Seq Scan",
                            "Relation Name": "spans_d02",
                            "Actual Loops": 0,
                        },
                    ],
                }
            }
        ]
        shape = runner.plan_shape(explain, 3)
        self.assertEqual(
            (shape["partitions_scanned"], shape["partitions_pruned"]), (1, 2)
        )


class ReportTest(unittest.TestCase):
    def test_withheld_percentiles_and_spread(self):
        self.assertEqual(
            report.timing({"p50": 1.5, "p95": None, "p99": None, "n": 30}),
            "1.5 / – / – (n=30)",
        )
        self.assertEqual(
            report.spread({"median": 2048, "min": 1024, "max": 4096}, 1024),
            "2 (1–4)",
        )
        self.assertEqual(report.spread({"median": None, "min": None, "max": None}), "–")


if __name__ == "__main__":
    unittest.main()
