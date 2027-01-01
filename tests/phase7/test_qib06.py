import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.phase7.select_carrier import protocol
from tools.phase7.qib06 import contract, report, run, storage
from tools.phase7.select_site import measurement_plan, seal_binding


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


class FixtureStorageTest(unittest.TestCase):
    """The cooler cells read evicted pages from the fixture's device, so a run has to say which device that was."""

    def described(self, mount_id, other_mounts=b""):
        """Describe a fixture on a simulated machine where the kernel reaches it through the given mount."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "proc/self").mkdir(parents=True)
            (root / "proc/self/mountinfo").write_bytes(
                b"21 1 259:1 / / rw,relatime shared:1 - ext4 /dev/root rw,discard\n"
                b"91 21 259:9 / /mnt/fast/pilot rw - xfs /dev/hidden rw\n"
                b"90 21 259:5 / /mnt/fast rw,noatime shared:2 - ext4 /dev/disk2 rw\n"
                b"92 90 0:40 / /mnt/fast/memory rw - tmpfs none rw,size=64k\n" + other_mounts)
            disk = root / "sys/devices/disk2"
            for folder, values in ((disk / "queue", {"read_ahead_kb": "65536", "rotational": "0", "nr_requests": "1023",
                                                     "optimal_io_size": "33554432", "scheduler": "mq-deadline [none] bfq"}),
                                   (disk / "part1", {"partition": "1"})):
                folder.mkdir(parents=True)
                for name, value in values.items():
                    (folder / name).write_text(value + "\n")
            (root / "sys/dev/block").mkdir(parents=True)
            (root / "sys/dev/block/259:5").symlink_to(disk / "part1")
            with patch.object(storage, "mount_id", return_value=mount_id):
                return storage.describe(Path("/mnt/fast/pilot"), root)

    def test_description_names_the_disk_of_the_mount_the_kernel_uses(self):
        # The later mount on /mnt/fast hides the deeper one, and a scheduler loaded for another disk changes only the
        # list of the available ones.
        self.assertEqual(self.described("90"), {
            "file_system": "ext4", "mount_options": "rw,noatime", "super_options": "rw", "source": "/dev/disk2",
            "queue": {"nr_requests": "1023", "optimal_io_size": "33554432", "read_ahead_kb": "65536",
                      "rotational": "0", "scheduler": "none"}})

    def test_description_without_a_block_device_says_so(self):
        described = self.described("92")
        self.assertEqual((described["file_system"], described["queue"]), ("tmpfs", None))

    def test_a_foreign_mount_with_any_name_does_not_cost_the_run(self):
        # The kernel lists names as bytes.  The last description of a run comes after its visits, before the seal.
        foreign = b"93 21 0:41 / /mnt/caf\xe9 rw - tmpfs none rw\n"
        self.assertEqual(self.described("90", foreign), self.described("90"))

    def test_a_mount_that_is_not_listed_is_an_error_and_not_a_verdict(self):
        with self.assertRaises(ValueError):
            self.described("99")

    def test_description_asks_the_running_kernel(self):
        self.assertEqual(storage.describe(Path("/proc/self"))["file_system"], "proc")

    def test_only_a_narrow_distribution_is_steady(self):
        constant = storage.summarize([210_000 + 50 * i for i in range(1000)])
        self.assertEqual((constant["reads"], constant["steady"]), (1000, True))
        network = [230_000] * 985 + [700_000] * 15
        self.assertFalse(storage.summarize(network)["steady"])
        one_stall = [210_000] * 999 + [20_922_000]
        self.assertEqual(storage.summarize(one_stall)["p99_ns"], 210_000)
        self.assertFalse(storage.summarize(one_stall)["steady"])

    def test_probe_reads_the_largest_relation_file_past_the_page_cache(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            base = Path(tmp) / "data/base/5"
            base.mkdir(parents=True)
            (base / "100").write_bytes(bytes(64 * 8192))
            (base / "101").write_bytes(bytes(8192))
            try:
                os.close(os.open(base / "100", os.O_RDONLY | os.O_DIRECT))
            except OSError as error:
                self.skipTest(f"the file system of the source tree has no direct reads: {error}")
            self.assertEqual(storage.relation_file(Path(tmp)), base / "100")
            latencies = storage.probe(base / "100", 20, 0)
            self.assertEqual(len(latencies), 20)
            self.assertGreater(min(latencies), 0)

    def test_an_error_of_the_check_is_not_a_verdict(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "pilot/data/base/5"
            base.mkdir(parents=True)
            (base / "100").write_bytes(bytes(64 * 8192))
            for arguments in ([f"{tmp}/missing"], [f"{tmp}/pilot", "--reads", "10"]):
                with (self.subTest(arguments=arguments), patch.object(sys, "argv", ["storage", *arguments]),
                      contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stopped):
                    storage.main()
                self.assertEqual(stopped.exception.code, 2)

    def test_the_frozen_run_identity_covers_the_storage_of_the_data(self):
        def manifest(kind):
            with (patch.object(run, "installed_identity", return_value={}), patch.object(run, "relation_paths", return_value=[]),
                  patch.object(run, "fixture_inputs", return_value={"corpus.json": IDENTITY, "oltp.sql": IDENTITY}),
                  patch.object(contract, "seal", return_value={}),
                  patch.object(storage, "describe", side_effect=lambda path: {"path": str(path), "file_system": kind})):
                with tempfile.TemporaryDirectory() as tmp:
                    calibration = Path(tmp) / "calibration.json"
                    calibration.write_text("{}")
                    return run.run_manifest(Path("/pilot"), Path("/build"), Path("/site/site.so"), calibration, False, False)
        steady = manifest("ext4")
        self.assertEqual(steady["fixture_storage"], {"path": "/pilot/data/base", "file_system": "ext4"})
        self.assertNotEqual(contract.object_sha256(steady), contract.object_sha256(manifest("xfs")))
        self.assertEqual(steady["driver"], run.driver_identity())


class SharedSessionSettingsTest(unittest.TestCase):
    """The settings module of the measured site also issues statements in every timed session of the pilot."""

    def test_the_frozen_run_identity_covers_the_shared_modules(self):
        driver = run.driver_identity()
        for module in (protocol, measurement_plan, seal_binding):
            path = Path(module.__file__)
            self.assertEqual(driver[path.name], contract.file_sha256(path))
        self.assertIn("storage.py", driver)

    def test_a_server_cap_below_the_recorded_io_limit_is_refused(self):
        # PostgreSQL 18 keeps showing io_combine_limit while io_max_combine_limit makes the reads smaller.
        settings = {"work_mem": ("4096", "kB"), "shared_buffers": ("16384", "8kB"), "temp_buffers": ("1024", "8kB"),
                    "hash_mem_multiplier": ("2", None), "effective_cache_size": ("524288", "8kB"),
                    "effective_io_concurrency": ("16", None), "maintenance_io_concurrency": ("16", None),
                    "io_combine_limit": ("16", "8kB")}

        def observed(**changes):
            rows = [(name.encode(), value.encode(), unit.encode() if unit else None)
                    for name, (value, unit) in {**settings, **changes}.items()]
            with patch.object(protocol, "query") as query, patch.object(protocol, "data_rows", return_value=rows):
                observation = measurement_plan.observe_configuration(None, 4096)
            self.assertIn("'io_max_combine_limit'", query.call_args.args[1])
            return observation
        recorded = {name: list(value) for name, value in settings.items()}
        self.assertEqual(observed(), recorded)
        self.assertEqual(observed(io_max_combine_limit=("16", "8kB")), recorded)
        with self.assertRaisesRegex(ValueError, "io_max_combine_limit"):
            observed(io_max_combine_limit=("8", "8kB"))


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


class ReceiptGateTest(unittest.TestCase):
    """The current sealed matrix must prove the native/provider receipt contract."""

    def setUp(self):
        self.corpus = fixture()
        self.visits = timed(observations(self.corpus), self.latency)
        seal = "a" * 64
        sample = "b" * 64
        windows = {}
        for form in ("literal", "bind"):
            name = f"{report.group_name(form, 'fresh', 1)}-{sample[:16]}"
            windows[name] = {"form": form, "instance": "fresh", "sessions": 1,
                             "lower": [1, 0], "upper": [1, 0]}
        self.calibration = {"schema": report.PROFILE_SCHEMA, "sample_sha256": sample,
                            "data_seal_sha256": seal, "axes": ["concurrent_queries", "spill_bytes"],
                            "windows": windows}
        stock = dict.fromkeys(contract.BASELINE_SETTINGS)
        stock.update(dict.fromkeys(contract.BASELINE_SETTINGS[:3], ""))
        for visit in self.visits:
            mode = visit["mode"]
            settings = stock if mode == "postgresql" else {
                **stock, "shared_preload_libraries": "pg_duckdb,/site,pg_qi",
                "pg_qi.enabled": "on", "pg_qi.routing_mode": mode,
                "duckdb.force_execution": "off", "qi_select_test.data_seal": seal,
            }
            visit["memory_peak_bytes"] = 1024
            visit["backend_observations"] = [
                {"pid": 100 + worker, "cpu_affinity": [0, 1, 2, 3], "settings": settings,
                 "mapped_extension_libraries": [] if mode == "postgresql" else ["pg_qi.so"],
                 "maps_status": "read", "rss_hwm_kib": 1024, "wchar": 0}
                for worker in range(visit["clients"])
            ]
            for row in visit["requests"]:
                row.update(row_count=1, rows_sha256="c" * 64, types=[23], transaction="I")
                if mode == "postgresql":
                    continue
                if mode in ("off", "shadow"):
                    row["receipt"] = "none"
                elif visit["clients"] == 1 and visit["cache"] == "warm" and row["kind"] in contract.ANALYTIC:
                    form = row["kind"].split("_", 1)[1]
                    name = f"{report.group_name(form, 'fresh', 1)}-{sample[:16]}"
                    row["receipt"] = (f"sequence={row['index'] + 1};engine=duckdb;eligible=pass;safe=pass;"
                                      f"beneficial=pass;provider_scans=1;reason=selected;delivery=materialized;"
                                      f"proposals=1;invocation={'simple' if form == 'literal' else 'custom_bind'};"
                                      f"protocol=text;provider=pg_duckdb;plan=1;profile={name};workload=1,0")
                else:
                    row["receipt"] = "not_observed;reason=uncalibrated;engine=postgresql"
        cancellation = dict(status="PASS", delegated_scan=True, sent=True, session_recovered=True,
                            sqlstate="57014", elapsed_ms=1.0)
        selected = {"engine": "duckdb", "provider_scans": "1"}
        self.controls = {"cancellations": [cancellation] * 12,
                         "stop": dict(status="PASS", elapsed_seconds=1.0, stack_identity_matches=True,
                                      awaiting_bind=True, portal_closed=True, portal_receipt=selected,
                                      native_restore={"engine": "postgresql"}, restored=selected,
                                      data_seal=dict.fromkeys(("initial", "stopped", "restored"), seal))}

    @staticmethod
    def latency(visit, row):
        if row["kind"] not in contract.ANALYTIC:
            return 100_000
        if visit["mode"] == "qualified" and visit["clients"] == 1 and visit["cache"] == "warm":
            return 500_000
        return 1_000_000

    def sealed_result(self, schema=None):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            contract.write_json(root / "corpus.json", self.corpus)
            contract.write_json(root / "calibration.json", self.calibration)
            manifest = {"schema": contract.RUN_SCHEMA if schema is None else schema,
                        "purpose": "confirmation", "host": {"cpu_affinity": [0, 1, 2, 3]},
                        "corpus": contract.file_sha256(root / "corpus.json"),
                        "calibration": contract.file_sha256(root / "calibration.json")}
            contract.write_json(root / "manifest.json", manifest)
            identity = contract.object_sha256(manifest)
            with (root / "visits.jsonl").open("w") as stream:
                for visit in self.visits:
                    stream.write(json.dumps({**visit, "run": identity}) + "\n")
            contract.write_json(root / "controls.json", self.controls)
            files = ("manifest.json", "corpus.json", "calibration.json", "visits.jsonl", "controls.json")
            contract.write_json(root / "seal.json", contract.seal(root, files))
            return report.sealed_report(root, contract.file_sha256(root / "seal.json"))

    def row(self, mode, kind):
        visit = next(v for v in self.visits if v["mode"] == mode and v["cache"] == "cool")
        return next(r for r in visit["requests"] if r["kind"] == kind)

    def native_receipt(self, sequence, scans=0, reason="capacity"):
        profile = next(name for name, window in self.calibration["windows"].items() if window["form"] == "bind")
        return (f"sequence={sequence};engine=postgresql;eligible=pass;safe=pass;beneficial=pass;"
                f"provider_scans={scans};reason={reason};delivery=native;proposals=1;invocation=custom_bind;"
                f"protocol=text;provider=pg_duckdb;plan=1;profile={profile};workload=1,0")

    def test_complete_sealed_report_rejects_invalid_native_scan_receipts(self):
        self.assertEqual(self.sealed_result()["status"], "PASS")
        cases = (("postgresql", "object", 1, "resource_completion"),
                 ("off", "object", 1, "resource_completion"),
                 ("shadow", "object", 1, "resource_completion"),
                 ("qualified", "object", 1, "resource_completion"),
                 ("qualified", "analytic_bind", 1, "stats_unconfident"),
                 ("qualified", "object", None, "capacity"))
        for mode, kind, scans, reason in cases:
            with self.subTest(mode=mode, kind=kind, scans=scans, reason=reason):
                row = self.row(mode, kind)
                prior = row.get("receipt")
                raw = self.native_receipt(row["index"] + 1, scans or 0, reason)
                if scans is None:
                    raw = raw.replace(";provider_scans=0", "")
                row["receipt"] = raw
                result = self.sealed_result()
                if prior is None:
                    del row["receipt"]
                else:
                    row["receipt"] = prior
                self.assertEqual(result["gates"]["false_accepts"], "FAIL")
                self.assertEqual(result["status"], "FAIL")

    def test_qualified_analytic_completion_fallback_is_valid(self):
        row = self.row("qualified", "analytic_bind")
        row["receipt"] = self.native_receipt(row["index"] + 1, 1, "time_completion")
        result = self.sealed_result()
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["postgresql_results_after_provider_scan"], 1)

    def test_completion_fallback_requires_calibrated_provider_work(self):
        row = self.row("qualified", "analytic_bind")
        raw = self.native_receipt(row["index"] + 1, 1, "time_completion")
        profile = report.receipt_fields(raw)["profile"]
        for invalid in (raw.replace(profile, "missing-profile"), raw.replace(";workload=1,0", ""),
                        raw.replace("workload=1,0", "workload=1,536870913"),
                        raw.replace(";invocation=custom_bind", ""), raw.replace(";protocol=text", ""),
                        raw.replace(";plan=1", "")):
            with self.subTest(receipt=invalid):
                row["receipt"] = invalid
                self.assertEqual(self.sealed_result()["gates"]["false_accepts"], "FAIL")
        # Even a grant within a supplied profile must satisfy the pilot's spill bound.
        excessive = 536870913
        self.calibration["windows"][profile]["upper"][1] = excessive
        row["receipt"] = raw.replace("workload=1,0", f"workload=1,{excessive}")
        result = self.sealed_result()
        self.assertEqual(result["duckdb_maximum_declared_spill_bytes"], excessive)
        self.assertEqual(result["gates"]["duckdb_spill_write_observation"], "FAIL")

    def test_scans_require_an_attested_plan_fingerprint(self):
        visit = next(v for v in self.visits if v["mode"] == "qualified" and v["clients"] == 1
                     and v["cache"] == "warm")
        row = next(r for r in visit["requests"] if r["kind"] == "analytic_bind")
        for raw in (row["receipt"], self.native_receipt(row["index"] + 1, 1, "time_completion")):
            with self.subTest(receipt=raw):
                row["receipt"] = raw.replace(";plan=1;", ";plan=0;")
                self.assertEqual(self.sealed_result()["gates"]["false_accepts"], "FAIL")

    def test_native_receipt_requires_scan_and_proposal_evidence(self):
        row = self.row("qualified", "object")
        raw = self.native_receipt(row["index"] + 1)
        row["receipt"] = raw
        self.assertEqual(self.sealed_result()["status"], "PASS")
        for invalid in (raw.replace(";proposals=1", ""),
                        "not_observed;reason=uncalibrated;engine=postgresql;provider_scans=1"):
            with self.subTest(receipt=invalid):
                row["receipt"] = invalid
                self.assertEqual(self.sealed_result()["gates"]["false_accepts"], "FAIL")

    def test_smoke_checks_the_same_receipt_contract(self):
        visits = [next(v for v in self.visits if v["mode"] == mode and v["clients"] == 1
                       and v["cache"] == "warm") for mode in contract.MODES]
        self.assertEqual(run.check_smoke(visits, self.calibration),
                         {"postgresql": 0, "off": 0, "shadow": 0, "qualified": 10})
        shadow = next(v for v in visits if v["mode"] == "shadow")
        shadow["requests"][0]["receipt"] = self.native_receipt(1, 1, "time_completion")
        with self.assertRaisesRegex(ValueError, "unexpected engine or missing attestation in shadow"):
            run.check_smoke(visits, self.calibration)

    def test_smoke_rejects_stale_receipt_sequence(self):
        visits = [next(v for v in self.visits if v["mode"] == mode and v["clients"] == 1
                       and v["cache"] == "warm") for mode in contract.MODES]
        qualified = next(v for v in visits if v["mode"] == "qualified")
        first, second = [r for r in qualified["requests"] if r["kind"] == "analytic_bind"][:2]
        second["receipt"] = first["receipt"]
        with self.assertRaisesRegex(ValueError, "stale execution receipt"):
            run.check_smoke(visits, self.calibration)

    def test_current_focused_run_checks_the_same_receipt_contract(self):
        visits = [v for v in self.visits if v["cache"] == "cool"]
        for ordinal, visit in enumerate(visits):
            visit["ordinal"] = ordinal
        self.assertTrue(report.focused(self.corpus, visits, COOL, IDENTITY, self.calibration)["valid"])
        row = self.row("qualified", "object")
        row["receipt"] = self.native_receipt(row["index"] + 1, 1, "time_completion")
        result = report.focused(self.corpus, visits, COOL, IDENTITY, self.calibration)
        self.assertFalse(result["valid"])
        self.assertEqual(result["unexpected_delegations"], 1)

    def test_current_focused_run_rejects_stale_receipt_sequence(self):
        visits = [v for v in self.visits if v["cache"] == "cool"]
        for ordinal, visit in enumerate(visits):
            visit["ordinal"] = ordinal
        qualified = next(v for v in visits if v["mode"] == "qualified" and v["clients"] == 1)
        first, second = [r for r in qualified["requests"] if r["kind"] == "analytic_bind"][:2]
        first["receipt"] = second["receipt"] = self.native_receipt(first["index"] + 1, 1, "time_completion")
        with self.assertRaisesRegex(ValueError, "stale execution receipt"):
            report.focused(self.corpus, visits, COOL, IDENTITY, self.calibration)


if __name__ == "__main__":
    unittest.main()
