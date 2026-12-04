"""PQ-89: attribute the per-read cost of each loaded layer on the pilot's short reads."""

import unittest

from tools.phase7.qib06 import attribution


class AttributionPlanTest(unittest.TestCase):
    def test_every_configuration_takes_every_position_once_per_cycle(self):
        names = [config.name for config in attribution.CONFIGURATIONS]
        self.assertEqual(names, ["stock", "duckdb", "off", "off+show", "shadow", "shadow+show"])
        plan = attribution.plan(len(names))
        self.assertEqual(len(plan), len(names))
        for position in range(len(names)):
            self.assertEqual(sorted(order[position] for order in plan), sorted(names))
        for order in plan:
            self.assertEqual(sorted(order), sorted(names))

    def test_only_whole_rotations_are_accepted(self):
        self.assertEqual(len(attribution.plan(12)), 12)
        for cycles in (0, 5, 8):
            with self.subTest(cycles=cycles), self.assertRaisesRegex(ValueError, "multiple"):
                attribution.plan(cycles)

    def test_configurations_load_only_their_layers(self):
        by_name = {config.name: config for config in attribution.CONFIGURATIONS}
        self.assertEqual(by_name["stock"].preload("/site.so"), "")
        self.assertEqual(by_name["duckdb"].preload("/site.so"), "pg_duckdb")
        self.assertEqual(by_name["off"].preload("/site.so"), "pg_duckdb,/site.so,pg_qi")
        self.assertEqual((by_name["off"].mode, by_name["off"].show), ("off", False))
        self.assertEqual((by_name["shadow+show"].mode, by_name["shadow+show"].show), ("shadow", True))
        self.assertIsNone(by_name["duckdb"].mode)

    def test_summary_reports_each_layer_against_the_one_below(self):
        base = [100_000 + i for i in range(1000)]
        samples = {
            "stock": base, "duckdb": [v + 2_000 for v in base], "off": [v + 3_000 for v in base],
            "off+show": [v + 4_000 for v in base], "shadow": [v + 13_000 for v in base],
            "shadow+show": [v + 14_000 for v in base],
        }
        rounds = {name: [values[:500], values[500:]] for name, values in samples.items()}
        summary = attribution.summarize(samples, rounds)
        self.assertEqual(summary["configurations"]["stock"]["count"], 1000)
        layers = summary["layers"]
        self.assertEqual(layers["pg_duckdb loaded"]["median_delta_ns"], 2_000)
        self.assertEqual(layers["pg_qi and site, off"]["median_delta_ns"], 1_000)
        self.assertEqual(layers["pg_qi shadow over off"]["median_delta_ns"], 10_000)
        self.assertEqual(layers["receipt SHOW between reads (off)"]["median_delta_ns"], 1_000)
        self.assertEqual(layers["receipt SHOW between reads (shadow)"]["median_delta_ns"], 1_000)
        self.assertEqual(layers["pg_qi shadow over off"]["rounds_higher"], 2)
        self.assertEqual(summary["configurations"]["shadow"]["vs_stock"]["p95_delta_ns"], 13_000)


if __name__ == "__main__":
    unittest.main()
