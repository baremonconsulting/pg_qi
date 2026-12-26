"""Contract checks for the seeded, test-only differential corpus."""

import unittest

from tools.phase7 import run_differential


def arm_line(before="intrans", after="intrans", rollback="idle", workers="2"):
    return "\t".join(("ARM4", "complete", "ok", "", "1", "10:10:",
                       "101", "postgres", "tester", "5", "10", "none",
                       "none", "before", "after", "complete",
                       before, after, rollback, workers))


class AcquisitionEvidenceTests(unittest.TestCase):
    def test_enhanced_arm_reports_actual_transaction_and_worker_state(self):
        arm = run_differential.parse_arm(arm_line())
        self.assertEqual(arm["transaction_state"], {
            "before": "intrans", "after": "intrans", "after_rollback": "idle"})
        self.assertEqual(arm["provider_workers"], 2)
        self.assertIsNone(run_differential.transaction_state_failure(arm, 2))
        self.assertEqual(run_differential.transaction_state_failure(arm, 0),
                         "provider_workers_mismatch")
        for field in arm["transaction_state"]:
            changed = dict(arm, transaction_state=dict(arm["transaction_state"]))
            changed["transaction_state"][field] = "unknown"
            self.assertEqual(run_differential.transaction_state_failure(changed, 2),
                             "transaction_state_mismatch")

    def test_error_requires_failed_transaction_before_rollback(self):
        fields = arm_line(after="inerror").split("\t")
        fields[2:4] = ["server_error", "22012"]
        fields[15] = "error"
        arm = run_differential.parse_arm("\t".join(fields))
        self.assertIsNone(run_differential.transaction_state_failure(arm, 2))
        arm["transaction_state"]["after"] = "intrans"
        self.assertEqual(run_differential.transaction_state_failure(arm, 2),
                         "transaction_state_mismatch")

    def test_legacy_arm_cannot_supply_new_evidence(self):
        fields = arm_line().split("\t")[:16]
        fields[0] = "ARM3"
        arm = run_differential.parse_arm("\t".join(fields))
        self.assertNotIn("transaction_state", arm)
        self.assertEqual(run_differential.transaction_state_failure(arm, 2),
                         "transaction_evidence_missing")
        with self.assertRaises(run_differential.DifferentialError):
            run_differential.parse_arm(arm_line(workers="-1"))
        with self.assertRaises(run_differential.DifferentialError):
            run_differential.parse_arm(arm_line(before="invented"))

    def test_provider_notices_distinguish_launched_workers_from_serial_scan(self):
        log = ("NOTICE:  (PGDuckDB/PostgresTableReader)\n\n"
               "QUERY: SELECT id FROM a\nRUNNING: ON 2 PARALLEL WORKER(S).\n"
               "EXECUTING:\nSeq Scan\n"
               "NOTICE:  (PGDuckDB/PostgresTableReader)\n\n"
               "QUERY: SELECT id FROM b\nRUNNING: IN PROCESS THREAD.\n"
               "EXECUTING:\nSeq Scan\n")
        self.assertEqual(run_differential.scan_worker_counts(log), [2, 0])
        self.assertEqual(run_differential.scan_worker_counts("unrelated notice"), [])
        with self.assertRaises(run_differential.DifferentialError):
            run_differential.scan_worker_counts("(PGDuckDB/PostgresTableReader)\n")


class GeneratedCorpusTests(unittest.TestCase):
    def test_fixed_seeds_vary_cases_and_keep_all_required_families(self):
        from tools.phase7 import generated_differential as gen

        self.assertEqual(len(set(gen.FIXED_SEEDS)), 3)
        fingerprints = set()
        for seed in gen.FIXED_SEEDS:
            cases = gen.generate_cases(seed)
            self.assertEqual(cases, gen.generate_cases(seed))
            self.assertEqual(len(cases), len({case.name for case in cases}))
            self.assertTrue({"projection", "join", "aggregate", "group_by",
                             "distinct", "order_limit", "typed", "parallel_scan"}
                            <= {case.family for case in cases})
            self.assertTrue(any("JOIN " in c.sql for c in cases))
            self.assertTrue(any("count(DISTINCT" in c.sql for c in cases))
            self.assertTrue(any("GROUP BY" in c.sql for c in cases))
            self.assertTrue(any("ORDER BY" in c.sql and "LIMIT" in c.sql and c.ordered
                                for c in cases))
            self.assertTrue(any(not c.ordered for c in cases))
            self.assertTrue(any(any(value is None for _, value in c.bindings) for c in cases))
            oids = {oid for c in cases for oid, _ in c.bindings}
            self.assertTrue({16, 20, 21, 23, 25, 1043, 1082, 1083, 1114,
                             1184, 1700, 2950} <= oids)
            fingerprints.add(tuple((c.sql, c.bindings) for c in cases))
            self.assertEqual(gen.fixture_sql(seed), gen.fixture_sql(seed))
            self.assertIn("-9223372036854775808", gen.fixture_sql(seed))
            self.assertIn("32767", gen.fixture_sql(seed))
        self.assertEqual(len(fingerprints), 3)

    def test_no_inconclusive_or_error_can_pass_generated_positive_case(self):
        from tools.phase7 import generated_differential as gen

        evidence = {arm: {"transaction_state": {
                    "before": "intrans", "after": "intrans", "after_rollback": "idle"},
                    "provider_workers": 2, "scan_workers": [2] if arm == "forced" else []}
                    for arm in ("native", "forced", "shadow")}
        report = {"result": "PASS", "reason": "three_arm_equivalent",
                  "comparisons": [{"arms": ["native", "forced"], "result": "PASS"},
                                  {"arms": ["native", "shadow"], "result": "PASS"}],
                  "execution_evidence": evidence}
        self.assertEqual(gen.case_verdict(report, 2, require_scan=True)["result"], "PASS")
        self.assertNotEqual(gen.case_verdict(dict(report, comparisons=[]), 2)["result"], "PASS")
        for verdict in ("INCONCLUSIVE", "ERROR_PARITY", "FAIL", "INVALID"):
            self.assertNotEqual(gen.case_verdict(dict(report, result=verdict), 2)["result"],
                                "PASS")
        evidence["forced"]["scan_workers"] = [0]
        self.assertNotEqual(gen.case_verdict(report, 2, require_scan=True)["result"], "PASS")
        evidence["forced"]["provider_workers"] = 0
        self.assertNotEqual(gen.case_verdict(report, 2)["result"], "PASS")

    def test_reduction_retains_only_the_same_reproduced_failure(self):
        from tools.phase7 import generated_differential as gen

        initial = gen.FixtureSize(left=32, right=16, scan=16, typed=4)

        def replay(size):
            if size.left >= 8:
                return {"result": "FAIL", "reason": "descriptor_mismatch"}
            return {"result": "INCONCLUSIVE", "reason": "force_declined"}

        reduced, attempts = gen.reduce_fixture(
            initial, ("FAIL", "descriptor_mismatch"), replay, max_attempts=20)
        self.assertEqual(reduced.left, 8)
        self.assertLess(reduced.right, initial.right)
        self.assertTrue(attempts)
        self.assertTrue(any(not attempt["accepted"] for attempt in attempts))

    def test_watchdog_requires_sustained_same_backend_and_query(self):
        from tools.phase7 import generated_differential as gen

        tracker = gen.ParallelFinishWatch(threshold=60, max_gap=12)
        key = (42, "backend-start", "query-start")
        for t in range(0, 60, 5):
            self.assertEqual(tracker.observe({key}, t), [])
        self.assertEqual(tracker.observe({key}, 60), [key])
        replacement = (42, "backend-start", "new-query")
        self.assertEqual(tracker.observe({replacement}, 65), [])
        self.assertEqual(tracker.observe({replacement}, 100), [])


if __name__ == "__main__":
    unittest.main()
