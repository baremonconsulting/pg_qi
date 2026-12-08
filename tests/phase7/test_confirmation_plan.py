import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tools.phase7.select_site.measurement_plan import FORMS, GROUPS, PROFILE_SCHEMA, group_name, instance_confirmation_plan


ROOT = Path(__file__).resolve().parents[2]
REPORT = ROOT / "tools/phase7/select_site/report.py"
MEASURE = ROOT / "tools/phase7/select_site/measure.py"
HASH = "0" * 64
CALIBRATION_INPUTS = [190001, 580001, 840001]


def stage_report(lane, sequence):
    """A stage report (PQ-84) that fits inside the 4 ms native and 2 ms provider completions below."""
    if lane == "native":
        # With routing off pg_qi still times its own decision (qualification_ns), as on Azure (about 260 ns).
        return ("version=1;run=1;receipt_sequence=0;sqlstate=00000;planner_ns=100000;qualification_ns=260;"
                "transport_ns=na;provider_ns=na;materialise_ns=na;delivery_ns=50000;first_row_ns=3000000;"
                "run_ns=3500000")
    return (f"version=1;run=2;receipt_sequence={sequence};sqlstate=00000;planner_ns=100000;qualification_ns=200000;"
            "transport_ns=10000;provider_ns=1500000;materialise_ns=1000000;delivery_ns=50000;first_row_ns=1800000;"
            "run_ns=1900000")


class ConfirmationPlanTest(unittest.TestCase):
    def run_report(self, rows, calibration):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / "calibration.json").write_text(json.dumps(calibration))
            (directory / "confirmation-samples.json").write_text(json.dumps(rows))
            result = subprocess.run([sys.executable, "-O", str(REPORT), str(directory)],
                                    capture_output=True, text=True, check=False)
            report_path = directory / "confirmation-report.json"
            report = json.loads(report_path.read_text()) if report_path.exists() else None
        return result, report

    def test_missing_pairs_are_invalid(self):
        rows, calibration = self.instance_confirmation()
        result, report = self.run_report([row for row in rows if row["block"] < 60], calibration)
        self.assertEqual(result.returncode, 2)
        self.assertIn("missing", result.stderr)
        self.assertIsNone(report)

    def test_duplicate_pair_entry_is_invalid(self):
        rows, calibration = self.instance_confirmation()
        result, report = self.run_report(rows + [rows[0]], calibration)
        self.assertEqual(result.returncode, 2)
        self.assertIn("duplicate", result.stderr)
        self.assertIsNone(report)

    def test_unknown_entries_are_invalid(self):
        rows, calibration = self.instance_confirmation()
        for field, value in (("block", 1000000), ("form", "generic"), ("lane", "other"), ("instance", "other"),
                             ("sessions", 2)):
            with self.subTest(field=field):
                result, report = self.run_report(rows + [{**rows[0], field: value}], calibration)
                self.assertEqual(result.returncode, 2)
                self.assertIn("unplanned", result.stderr)
                self.assertIsNone(report)

    def test_wrong_input_is_invalid(self):
        rows, calibration = self.instance_confirmation()
        rows[0]["input"] = 1
        result, report = self.run_report(rows, calibration)
        self.assertEqual(result.returncode, 2)
        self.assertIn("wrong input", result.stderr)
        self.assertIsNone(report)

    def test_complete_but_unbeneficial_measurement_fails(self):
        rows, calibration = self.instance_confirmation()
        for row in rows:
            row["completion_ms"] = 4.0
        result, report = self.run_report(rows, calibration)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("paired-ratio bound", result.stderr)
        self.assertIsNone(report)

    @staticmethod
    def instance_confirmation():
        windows = {}
        rows = []
        for block, (instance, form, sessions, value, lanes) in enumerate(instance_confirmation_plan()):
            identity = GROUPS.index((instance, form, sessions)) + 1
            name = f"{group_name(form, instance, sessions)}-{HASH[:16]}"
            windows[name] = {"form": form, "instance": instance, "sessions": sessions, "lower": [identity],
                             "upper": [identity], "latency": {"completion_ms": [0, 8000000, 0, 8000000]}}
            for lane in lanes:
                sequence = 2 * block + 1
                rows.append(dict(block=block, instance=instance, form=form, sessions=sessions, lane=lane, input=value,
                                 result=["1"], cache_ppm=1000000, parse_ms=0.1,
                                 completion_ms=4.0 if lane == "native" else 2.0,
                                 witness=f"sequence={sequence};engine=duckdb;provider_scans=1;profile={name};"
                                         f"workload={identity}",
                                 stages=stage_report(lane, sequence)))
        calibration = {"schema": PROFILE_SCHEMA, "sample_sha256": HASH, "windows": windows,
                       "calibration_inputs": CALIBRATION_INPUTS}
        return rows, calibration

    def test_a_calibration_without_the_instance_schema_is_rejected(self):
        """PQ-90: the per-form calibrations from before PQ-86 have no schema; the v4 windows replaced them."""
        rows, _ = self.instance_confirmation()
        legacy = {"sample_sha256": HASH, "profiles": {
            form: {"lower": [1], "upper": [1], "latency": {"completion_ms": [0, 8000000, 0, 8000000]}} for form in FORMS}}
        result, report = self.run_report(rows, legacy)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("unsupported calibration schema", result.stderr)
        self.assertIsNone(report)

    def test_instance_confirmation_needs_each_attested_window(self):
        rows, calibration = self.instance_confirmation()
        result, report = self.run_report(list(reversed(rows)), calibration)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(report), len(GROUPS))
        self.assertTrue(all(case["confirmed_pairs"] == 12 for case in report.values()))
        self.assertTrue(all(case["upper_95pct_median_paired_ratio"] == 0.5 for case in report.values()))
        for case in report.values():
            self.assertEqual(case["stages_ms"]["adopt"]["qualification_ms"], 0.2)
            self.assertEqual(case["stages_ms"]["native"]["provider_ms"], 0)
            self.assertAlmostEqual(case["stages_ms"]["adopt"]["outside_run_ms"], 0.1)
        wrong = next(row for row in rows if row["instance"] == "reused" and row["lane"] == "adopt")
        wrong["witness"] = wrong["witness"].replace("-reused-", "-fresh-")
        result, report = self.run_report(rows, calibration)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("wrong profile", result.stderr)
        self.assertIsNone(report)

    def test_confirmation_must_not_reuse_calibration_inputs(self):
        rows, calibration = self.instance_confirmation()
        calibration["calibration_inputs"] = CALIBRATION_INPUTS + [rows[0]["input"]]
        result, report = self.run_report(rows, calibration)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("reuses calibration inputs", result.stderr)
        self.assertIsNone(report)
        del calibration["calibration_inputs"]
        result, report = self.run_report(rows, calibration)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIsNone(report)

    def test_confirmation_needs_the_stage_report_of_each_run(self):
        cases = {
            "missing": lambda row: row.pop("stages"),
            "other receipt": lambda row: row.update(stages=row["stages"].replace(
                "receipt_sequence=", "receipt_sequence=9")),
            "outside completion": lambda row: row.update(completion_ms=1.0),
            "no provider stage": lambda row: row.update(stages=row["stages"].replace(
                "materialise_ns=1000000", "materialise_ns=na")),
        }
        for name, change in cases.items():
            with self.subTest(name):
                rows, calibration = self.instance_confirmation()
                change(next(row for row in rows if row["lane"] == "adopt"))
                result, report = self.run_report(rows, calibration)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIsNone(report)
        rows, calibration = self.instance_confirmation()
        native = next(row for row in rows if row["lane"] == "native")
        native["stages"] = stage_report("adopt", 0)
        result, report = self.run_report(rows, calibration)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("names a provider stage", result.stderr)


class MeasureCommandTest(unittest.TestCase):
    """PQ-90: measure.py runs one workload, with the repeat count and seed of its phase from run-all.sh."""

    def run_measure(self, *args, **env):
        with tempfile.TemporaryDirectory() as temporary:
            environment = {key: value for key, value in os.environ.items() if not key.startswith("PGQI_MEASURE_")}
            environment.update(PGQI_BENCH_DATA=temporary, PYTHONPATH=str(ROOT / "tests/phase7/select_carrier"), **env)
            return subprocess.run([sys.executable, str(MEASURE), temporary, *args], capture_output=True, text=True,
                                  check=False, env=environment, timeout=60)

    def test_only_the_triple_aggregate_is_measured(self):
        for aggregate in ("count", "distinct"):
            with self.subTest(aggregate=aggregate):
                result = self.run_measure(aggregate, "training", PGQI_MEASURE_REPEATS="4", PGQI_MEASURE_SEED="1")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("measures only the triple aggregate", result.stderr)

    def test_training_and_validation_need_their_repeat_count_and_seed(self):
        for missing in ("PGQI_MEASURE_REPEATS", "PGQI_MEASURE_SEED"):
            with self.subTest(missing=missing):
                env = {"PGQI_MEASURE_REPEATS": "4", "PGQI_MEASURE_SEED": "1"}
                del env[missing]
                result = self.run_measure("triple", "validation", **env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"{missing} is required", result.stderr)


if __name__ == "__main__":
    unittest.main()
