import json
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools.phase7.qib06 import contract, report, run
from tests.phase7.select_carrier.protocol import message, sql


IDENTITY = "a" * 64


def fixture():
    queries = [["object", 1]] * 80 + [["range", 1, 2, 0, 3, 4, 0, 10]] * 10
    queries += [["analytic_literal", 385001], ["analytic_bind", 710001]] * 5
    blocks = []
    for cell, (clients, cache) in enumerate(contract.CELLS):
        for index in range(12):
            rotation = (index + cell) % len(contract.MODES)
            order = contract.MODES[rotation:] + contract.MODES[:rotation]
            blocks.append(dict(clients=clients, cache=cache, index=index, order=order, queries=queries))
    return {"blocks": blocks}


def observations(corpus):
    results = []
    for ordinal, (block, mode) in enumerate(contract.schedule(corpus)):
        rows = [dict(index=i, kind=request[0], worker=i % block["clients"],
                     request_sha256=contract.object_sha256(request))
                for i, request in enumerate(block["queries"])]
        results.append(dict(clients=block["clients"], cache=block["cache"], index=block["index"],
                            mode=mode, ordinal=ordinal, run=IDENTITY, requests=rows))
    return results


class PilotContractTest(unittest.TestCase):
    def setUp(self):
        self.corpus = fixture()
        self.visits = observations(self.corpus)

    def test_grouped_analytic_forms_keep_one_typed_parameter(self):
        statement, oids = run.query_specs("grouped")["analytic_bind"]
        self.assertEqual(oids, (20,))
        self.assertIn("WHERE id >= $1 GROUP BY bucket ORDER BY bucket ASC NULLS FIRST", statement)
        self.assertEqual(run.frame(["analytic_literal", 580001], "grouped"),
                         (sql(statement.replace("$1", "BIGINT '580001'")),))
        values = struct.pack("!HHHIqH", 1, 1, 1, 8, 580001, 0)
        self.assertEqual(run.frame(["analytic_bind", 580001], "grouped"),
                         (message(b"B", b"\0analytic_bind\0" + values), message(b"D", b"P\0"),
                          message(b"E", b"\0" + struct.pack("!I", 0)), message(b"S")))
        self.assertEqual(run.query_specs()["analytic_bind"][1], (20, 1700))

    def test_grouped_receipt_requires_complete_typed_success_even_on_native_lane(self):
        from tools.phase7.select_site.measurement_plan import expected_grouped_descriptor

        row = {"kind": "analytic_literal", "analytic_input": 385001, "types": expected_grouped_descriptor(),
               "row_count": 65537, "command_tag": "SELECT 65537", "rows_sha256": "a" * 64,
               "sqlstate": "00000", "transaction": "I"}
        calibration = {"family": "grouped"}
        self.assertEqual(report.check_receipt("postgresql", 1, row, {}, calibration), (False, False))
        for key in ("analytic_input", "types", "command_tag", "rows_sha256", "transaction"):
            incomplete = dict(row)
            del incomplete[key]
            with self.subTest(key=key):
                self.assertEqual(report.check_receipt("postgresql", 1, incomplete, {}, calibration), (False, True))

    def test_exact_frozen_matrix(self):
        self.assertEqual(len(contract.validate_visits(self.corpus, self.visits, IDENTITY)), 192)

    def test_rejects_missing_duplicate_and_reordered_visits(self):
        cases = {
            "missing": self.visits[:-1],
            "duplicate": self.visits + self.visits[:1],
            "order": self.visits[:1] + self.visits[2:3] + self.visits[1:2] + self.visits[3:],
        }
        for name, visits in cases.items():
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, name):
                contract.validate_visits(self.corpus, visits, IDENTITY)

    def test_resume_uses_only_a_verified_prefix(self):
        prefix = self.visits[:101]
        self.assertEqual(len(contract.validate_visits(self.corpus, prefix, IDENTITY, allow_prefix=True)), 101)
        with self.assertRaisesRegex(ValueError, "order"):
            contract.validate_visits(self.corpus, prefix[:100] + self.visits[102:103],
                                     IDENTITY, allow_prefix=True)

    def test_rejects_wrong_build_and_tampered_frozen_request(self):
        self.visits[0]["run"] = "b" * 64
        with self.assertRaisesRegex(ValueError, "identity"):
            contract.validate_visits(self.corpus, self.visits, IDENTITY)
        self.visits[0]["run"] = IDENTITY
        self.visits[0]["requests"][0]["request_sha256"] = "b" * 64
        with self.assertRaisesRegex(ValueError, "request"):
            contract.validate_visits(self.corpus, self.visits, IDENTITY)

    def test_rejects_a_modified_or_partial_sealed_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "manifest.json").write_text(json.dumps({"identity": IDENTITY}))
            (root / "visits.jsonl").write_text('{"ordinal":0}\n')
            lock = contract.seal(root, ("manifest.json", "visits.jsonl"))
            contract.check_seal(root, lock, ("manifest.json", "visits.jsonl"))
            (root / "visits.jsonl").write_text('{"ordinal":1}\n')
            with self.assertRaisesRegex(ValueError, "checksum"):
                contract.check_seal(root, lock, ("manifest.json", "visits.jsonl"))
            (root / "visits.jsonl").write_text('{"ordinal":0}')
            with self.assertRaisesRegex(ValueError, "partial"):
                contract.load_jsonl((root / "visits.jsonl").read_bytes())

    def test_cutoffs_preserve_both_relative_and_absolute_limits(self):
        self.assertTrue(report.within_overhead(125000, 150000, 20, 25000))
        self.assertFalse(report.within_overhead(125000, 150001, 20, 100000))
        self.assertFalse(report.within_overhead(500000, 525001, 20, 25000))
        self.assertEqual(report.pair_bound([.4] * 9 + [1.01] * 3), 1.01)

    def test_stock_baseline_requires_empty_preloads_and_extension_settings(self):
        settings = dict.fromkeys(contract.BASELINE_SETTINGS)
        settings.update(dict.fromkeys(contract.BASELINE_SETTINGS[:3], ""))
        proof = {"settings": settings, "mapped_extension_libraries": [], "maps_status": "read"}
        self.assertTrue(contract.stock_baseline_valid(proof))
        self.assertFalse(contract.stock_baseline_valid({**proof, "mapped_extension_libraries": ["pg_qi.so"]}))
        self.assertFalse(contract.stock_baseline_valid({**proof, "settings": {**settings, "pg_qi.enabled": "off"}}))
        self.assertFalse(contract.stock_baseline_valid({**proof, "settings": {**settings, "shared_preload_libraries": "pg_qi"}}))
        self.assertTrue(contract.stock_baseline_valid({**proof, "mapped_extension_libraries": None,
                                                       "maps_status": "unavailable"}))

    def test_planned_run_rejects_mismatched_identity_before_timing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / "result"
            with patch.object(run, "run_manifest", return_value={"attempt_id": "confirmation-1"}), \
                    patch.object(run, "visit") as visit:
                with self.assertRaisesRegex(ValueError, "prospectively frozen identity"):
                    run.replay(root / "fixture", root / "build", root / "site", output,
                               False, False, False, attempt_id="confirmation-1", expected_identity=IDENTITY)
                visit.assert_not_called()
            self.assertFalse(output.exists())

    def test_complete_detail_keeps_every_visit_and_the_actual_slowest_cases(self):
        seal = "a" * 64
        manifest = {"host": {"cpu_affinity": [0, 1, 2, 3]}}
        identity = contract.object_sha256(manifest)
        base = dict.fromkeys(contract.BASELINE_SETTINGS)
        base.update(dict.fromkeys(contract.BASELINE_SETTINGS[:3], ""))
        extra = {"postgresql": 0, "off": 5000, "shadow": 8000, "qualified": 12000}
        for visit in self.visits:
            mode = visit["mode"]
            visit["run"] = identity
            visit["cache_prepared_ppm"] = 750000 if visit["cache"] == "cool" else 950000
            settings = base if mode == "postgresql" else {**base, "shared_preload_libraries": "pg_duckdb,/site,pg_qi",
                "pg_qi.enabled": "on", "pg_qi.routing_mode": mode, "duckdb.force_execution": "off",
                "qi_select_test.data_seal": seal}
            visit["backend_observations"] = [{"pid": 100 + worker, "cpu_affinity": [0, 1, 2, 3], "settings": settings,
                "mapped_extension_libraries": [] if mode == "postgresql" else ["pg_qi.so"], "maps_status": "read"}
                for worker in range(visit["clients"])]
            for row in visit["requests"]:
                latency = (1_000_000_000 if row["kind"] in contract.ANALYTIC else 100_000) + extra[mode]
                row.update(completion_ns=latency, first_row_ns=latency, receipt="engine=postgresql")
        slow = next(v for v in self.visits if (v["clients"], v["cache"], v["index"], v["mode"]) == (4, "cool", 3, "off"))
        slow["requests"][8].update(completion_ns=8_000_000, first_row_ns=8_000_000)
        result = report.qualification_detail(self.corpus, self.visits, {"data_seal_sha256": seal}, manifest)
        self.assertEqual(result["baseline_identity"]["status"], "PASS")
        self.assertEqual(result["baseline_identity"]["worker_counts"], dict.fromkeys(contract.MODES, 120))
        self.assertEqual(len(result["per_visit"]), 192)
        entry = result["per_visit"][slow["ordinal"]]
        self.assertEqual(entry["slowest_short_reads"][0]["request_index"], 8)
        self.assertEqual(entry["slowest_short_reads"][0]["completion_ns"], 8_000_000)
        layers = result["cell_layer_comparisons"]["1/warm"]
        self.assertEqual(layers["off_over_postgresql"]["pooled"]["p95_ns"]["delta_ns"], 5000)
        self.assertEqual(layers["shadow_over_off"]["pooled"]["p95_ns"]["delta_ns"], 3000)
        stock = next(v for v in self.visits if v["mode"] == "postgresql")
        stock["backend_observations"][0]["settings"] = {**base, "pg_qi.enabled": "off"}
        result = report.qualification_detail(self.corpus, self.visits, {"data_seal_sha256": seal}, manifest)
        self.assertEqual(result["baseline_identity"]["status"], "UNQUALIFIED")

    def test_bad_operational_controls_cannot_be_labelled_pass(self):
        case = dict(status="PASS", elapsed_ms=200.0, delegated_scan=True, sent=True,
                    session_recovered=True, sqlstate="57014")
        controls = {"cancellations": [case] * 12}
        self.assertEqual(report.cancellation_status(controls), "PASS")
        controls["cancellations"][0] = {**case, "elapsed_ms": 251.0}
        self.assertEqual(report.cancellation_status(controls), "FAIL")
        controls["cancellations"][0] = {**case, "sent": "false"}
        self.assertEqual(report.cancellation_status(controls), "FAIL")
        with self.assertRaisesRegex(ValueError, "STOP control status"):
            report.stop_status({"stop": {"status": "incomplete"}})

    def test_the_stop_control_has_one_rule_for_the_collector_and_the_report(self):
        """PQ-90: the restored read and the accepted portal each need exactly one DuckDB scan, as the collector records."""
        from tools.phase7.qib06 import controls as collector
        receipt = {"engine": "duckdb", "provider_scans": "1"}
        stop = dict(status="PASS", elapsed_seconds=3.0, portal_closed=True, awaiting_bind=True,
                    stack_identity_matches=True, accepted_portal=True, native_restore={"engine": "postgresql"},
                    restored=receipt, portal_receipt=receipt)
        self.assertEqual(report.stop_status({"stop": stop}), "PASS")
        two = {**receipt, "provider_scans": "2"}
        # A restore without one scan fails; a portal without one scan leaves STOP unproved, as the collector records.
        self.assertEqual(report.stop_status({"stop": {**stop, "restored": two}}), "FAIL")
        self.assertEqual(report.stop_status({"stop": {**stop, "portal_receipt": two}}), "NOT_RUN")
        self.assertEqual(report.stop_status({"stop": {**stop, "awaiting_bind": False}}), "NOT_RUN")
        seal = "a" * 64
        self.assertEqual(report.stop_status({"stop": stop}, seal), "FAIL")
        sealed_stop = {**stop, "data_seal": {"initial": seal, "stopped": seal, "restored": seal}}
        self.assertEqual(report.stop_status({"stop": sealed_stop}, seal), "PASS")
        sealed_stop["data_seal"]["restored"] = "b" * 64
        self.assertEqual(report.stop_status({"stop": sealed_stop}, seal), "FAIL")
        self.assertIs(collector.stop_verdict, report.stop_verdict)


COOL = ((1, "cool"), (4, "cool"))


def timed(visits, latency):
    """Give every request start, end and completion times; latency(visit, row) is the completion in ns."""
    for visit in visits:
        visit["cache_prepared_ppm"] = 750000 if visit["cache"] == "cool" else 950000
        clock = 1_000_000
        for row in visit["requests"]:
            completion = latency(visit, row)
            row.update(start_ns=clock, end_ns=clock + completion, completion_ns=completion,
                       first_row_ns=completion, sqlstate="00000")
            clock += completion + 1000
    return visits


class FocusedOverheadTest(unittest.TestCase):
    """PQ-89: repeat the pilot's cool-cache cells on their own, with the frozen visits and the pilot's limits."""

    def setUp(self):
        self.corpus = fixture()
        self.visits = observations(self.corpus)

    def focused_visits(self):
        cool = [visit for visit in self.visits if visit["cache"] == "cool"]
        for ordinal, visit in enumerate(cool):
            visit["ordinal"] = ordinal
        return cool

    def test_focused_schedule_keeps_the_frozen_visits_of_the_chosen_cells(self):
        planned = contract.focused_schedule(self.corpus, COOL)
        full = [(block["clients"], block["cache"], block["index"], mode)
                for block, mode in contract.schedule(self.corpus)]
        chosen = [(block["clients"], block["cache"], block["index"], mode) for block, mode in planned]
        self.assertEqual(chosen, [visit for visit in full if visit[1] == "cool"])
        self.assertEqual(len(planned), 96)
        for cells in ((), ((2, "cool"),), ((1, "hot"),)):
            with self.subTest(cells=cells), self.assertRaisesRegex(ValueError, "cell"):
                contract.focused_schedule(self.corpus, cells)

    def test_focused_visits_are_validated_against_their_own_schedule(self):
        cool = self.focused_visits()
        self.assertEqual(len(contract.validate_visits(self.corpus, cool, IDENTITY, cells=COOL)), 96)
        with self.assertRaisesRegex(ValueError, "missing"):
            contract.validate_visits(self.corpus, cool[:-1], IDENTITY, cells=COOL)
        warm = next(visit for visit in self.visits if visit["cache"] == "warm")
        with self.assertRaisesRegex(ValueError, "order"):
            contract.validate_visits(self.corpus, [warm] + cool[1:], IDENTITY, cells=COOL)
        with self.assertRaisesRegex(ValueError, "order"):
            contract.validate_visits(self.corpus, cool, IDENTITY)

    def test_focused_report_applies_the_pilot_overhead_rule_to_each_cell(self):
        # Short reads take 500 us natively; off adds 30 us at one session (outside p95 25 us) and shadow adds 10 us.
        extra = {"postgresql": 0, "off": 30_000, "shadow": 10_000, "qualified": 0}

        def latency(visit, row):
            base = 2_000_000_000 if row["kind"] in contract.ANALYTIC else 500_000 + row["index"] * 10
            return base + (extra[visit["mode"]] if visit["clients"] == 1 else 0)

        cool = timed(self.focused_visits(), latency)
        result = report.focused(self.corpus, cool, COOL, IDENTITY)
        one_off = result["cells"]["1/cool/off"]
        self.assertEqual(one_off["p95_overhead"]["delta_ns"], 30_000)
        self.assertEqual(one_off["p95_overhead"]["status"], "FAIL")
        self.assertEqual(one_off["p99_overhead"]["status"], "PASS")
        self.assertEqual(result["cells"]["1/cool/shadow"]["p95_overhead"]["status"], "PASS")
        self.assertEqual(result["cells"]["4/cool/off"]["p95_overhead"]["delta_ns"], 0)
        self.assertNotIn("p95_overhead", result["cells"]["1/cool/postgresql"])
        # The same rows give the same numbers through the confirmation report's limits.
        self.assertEqual([limit[0] for limit in report.OVERHEAD_LIMITS], ["p95", "p99"])
        # Each block pairs its own visits: the median short read of the mode minus the native one.
        paired = result["paired"]["1/cool/off"]
        self.assertEqual(paired["blocks"], 12)
        self.assertEqual(paired["slower_blocks"], 12)
        self.assertEqual(paired["median_block_delta_ns"], 30_000)
        self.assertEqual(result["paired"]["4/cool/shadow"]["median_block_delta_ns"], 0)

    def test_a_focused_run_with_errors_or_divergent_rows_is_invalid(self):
        def latency(visit, row):
            return 2_000_000_000 if row["kind"] in contract.ANALYTIC else 500_000

        cool = timed(self.focused_visits(), latency)
        for visit in cool:
            for row in visit["requests"]:
                row.update(row_count=1, rows_sha256="a" * 64, types=[["c", 20, -1, 0]], transaction="I")
        self.assertTrue(report.focused(self.corpus, cool, COOL, IDENTITY)["valid"])
        off = next(visit for visit in cool if visit["mode"] == "off")
        off["requests"][3]["rows_sha256"] = "b" * 64
        result = report.focused(self.corpus, cool, COOL, IDENTITY)
        self.assertEqual((result["valid"], result["parity_failures"]), (False, 1))
        off["requests"][3]["rows_sha256"] = "a" * 64
        off["requests"][4]["sqlstate"] = "57014"
        result = report.focused(self.corpus, cool, COOL, IDENTITY)
        self.assertFalse(result["valid"])
        self.assertEqual(result["errors"], {"1/cool/off/57014": 1} if off["clients"] == 1 else {"4/cool/off/57014": 1})

    def test_a_duckdb_execution_outside_qualified_analytic_reads_is_invalid(self):
        def latency(visit, row):
            return 2_000_000_000 if row["kind"] in contract.ANALYTIC else 500_000

        cool = timed(self.focused_visits(), latency)
        for visit in cool:
            for row in visit["requests"]:
                engine = "duckdb" if visit["mode"] == "qualified" and row["kind"] in contract.ANALYTIC else "postgresql"
                row["receipt"] = f"engine={engine}" if visit["mode"] != "postgresql" else ""
        self.assertEqual(report.focused(self.corpus, cool, COOL, IDENTITY)["unexpected_delegations"], 0)
        shadow = next(visit for visit in cool if visit["mode"] == "shadow")
        shadow["requests"][0]["receipt"] = "engine=duckdb"
        qualified = next(visit for visit in cool if visit["mode"] == "qualified")
        short = next(row for row in qualified["requests"] if row["kind"] not in contract.ANALYTIC)
        short["receipt"] = "engine=duckdb"
        result = report.focused(self.corpus, cool, COOL, IDENTITY)
        self.assertEqual((result["valid"], result["unexpected_delegations"]), (False, 2))

    def test_stage_comparison_keeps_every_visit_of_a_mode(self):
        from tools.phase7.qib06 import run

        def visit(mode, index):
            stages = ("version=1;run=1;receipt_sequence=0;sqlstate=00000;planner_ns=1000;qualification_ns=200;"
                      "transport_ns=na;provider_ns=na;materialise_ns=na;delivery_ns=500;first_row_ns=4000;run_ns=5000")
            row = dict(kind="object", receipt="none", stages=stages, first_row_ns=9000, completion_ns=10000 + index)
            return dict(mode=mode, requests=[row])

        visits = [visit("off", 0), visit("shadow", 0), visit("off", 1), visit("postgresql", 0)]
        visits[2].update(clients=4, cache="cool", index=7)
        compared = run.stage_comparison(visits)
        self.assertEqual([sample["client_completion_ns"] for sample in compared["off"]], [10000, 10001])
        self.assertEqual((compared["off"][1]["clients"], compared["off"][1]["cache"], compared["off"][1]["index"]),
                         (4, "cool", 7))
        self.assertEqual(len(compared["shadow"]), 1)
        self.assertNotIn("postgresql", compared)

    def test_a_focused_run_cannot_pass_for_a_confirmation(self):
        from tools.phase7.qib06 import run
        self.assertEqual(run.run_purpose(False, False, None), "confirmation")
        self.assertEqual(run.run_purpose(False, False, COOL), "focused")
        self.assertEqual(run.run_purpose(False, True, COOL), "diagnostic-focused")
        self.assertEqual(run.run_purpose(True, False, None), "smoke")


if __name__ == "__main__":
    unittest.main()
