"""Deterministic checks of the load harness helpers. Standard library only."""

import unittest

from benchmarks import distributions, stats, stops
from benchmarks.loopback import require_loopback


class StatsTest(unittest.TestCase):
    def test_nearest_rank(self):
        values = list(range(100, 0, -1))
        self.assertEqual(stats.percentile(values, 50), 50)
        self.assertEqual(stats.percentile(values, 95), 95)
        self.assertEqual(stats.percentile(values, 100), 100)
        self.assertEqual(stats.percentile([7], 99), 7)
        with self.assertRaises(ValueError):
            stats.percentile([], 50)

    def test_small_samples_publish_no_tail(self):
        self.assertEqual(
            stats.summarize(list(range(1, 201))),
            {"n": 200, "p50": 100, "p95": 190, "p99": None, "max": 200},
        )
        self.assertIsNotNone(stats.summarize([1] * 1000)["p99"])
        self.assertIsNone(stats.summarize([])["p50"])

    def test_spread_ignores_missing(self):
        self.assertEqual(
            stats.spread([3, None, 1, 2]), {"median": 2, "min": 1, "max": 3}
        )
        self.assertIsNone(stats.spread([None])["median"])


class DistributionTest(unittest.TestCase):
    def test_same_seed_same_inputs(self):
        self.assertEqual(distributions.payloads(50), distributions.payloads(50))
        self.assertNotEqual(distributions.payloads(50), distributions.payloads(50, 1))

    def test_shapes_and_shares(self):
        sample = distributions.payloads(2000)
        shapes = {size: (count, chars) for size, _, count, chars in distributions.SIZES}
        for name, texts in sample:
            count, chars = shapes[name]
            self.assertEqual(len(texts), count)
            self.assertTrue(all(len(text) == chars for text in texts))
        small = sum(name == "small" for name, _ in sample) / len(sample)
        self.assertAlmostEqual(small, 0.70, delta=0.05)


class LoopbackTest(unittest.TestCase):
    def test_accepts_loopback_literals(self):
        for url in ("http://127.0.0.1:9/x", "postgresql+asyncpg://u:p@[::1]:5/db"):
            self.assertEqual(require_loopback(url), url)

    def test_refuses_everything_else(self):
        for url in (
            "http://localhost/",
            "http://example.com/",
            "http://10.0.0.1/",
            "http://127.0.0.1.example.com/",
            "http://127.0.0.1@example.com/",
            "postgresql+asyncpg://u:p@127.0.0.1/db?host=example.com",
            "127.0.0.1",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                require_loopback(url)


class StopTest(unittest.TestCase):
    def check(self, **changes):
        state = {"elapsed": 1, "rss": 1, "free_disk": 10**12} | changes
        return stops.StopConditions(max_seconds=60).check(**state)

    def test_each_limit(self):
        self.assertIsNone(self.check())
        self.assertEqual(self.check(elapsed=60), "duration")
        self.assertEqual(self.check(rss=2 * 10**9), "memory")
        self.assertEqual(self.check(free_disk=1), "disk_free")
        self.assertEqual(self.check(database=2 * 10**9), "database_size")
        self.assertEqual(self.check(attempts=100, errors=51), "error_rate")

    def test_error_rate_needs_samples_and_can_be_off(self):
        self.assertIsNone(self.check(attempts=10, errors=10))
        off = stops.StopConditions(max_seconds=60, max_error_rate=None)
        self.assertIsNone(
            off.check(elapsed=1, rss=1, free_disk=10**12, attempts=100, errors=100)
        )


if __name__ == "__main__":
    unittest.main()
