import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tools.phase7.select_site.measurement_plan import (FORMS, GROUPS, PROFILE_SCHEMA, confirmation_plan, group_name,
                                                       instance_confirmation_plan)


REPORT = Path(__file__).resolve().parents[2] / "tools/phase7/select_site/report.py"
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


def sample_rows():
    return [
        {
            "block": block,
            "form": form,
            "lane": lane,
            "input": value,
            "result": ["1"],
            "witness": f"engine=duckdb;provider_scans=1;profile={form}-{HASH[:16]};workload=1",
            "first_row_ms": 1.0,
            "completion_ms": 4.0 if lane == "native" else 2.0,
            "cache_ppm": 1000000,
            "parse_ms": 0.1 if form == "bind" else None,
        }
        for block, (form, value, lanes) in enumerate(confirmation_plan())
        for lane in lanes
    ]


class ConfirmationPlanTest(unittest.TestCase):
    def run_report(self, rows, calibration=None):
        calibration = calibration or {
            "sample_sha256": HASH,
            "profiles": {
                form: {"lower": [1], "upper": [1], "latency": {"completion_ms": [0, 8000000, 0, 8000000]}}
                for form in FORMS
            },
        }
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / "calibration.json").write_text(json.dumps(calibration))
            (directory / "confirmation-samples.json").write_text(json.dumps(rows))
            result = subprocess.run([sys.executable, "-O", str(REPORT), str(directory)],
                                    capture_output=True, text=True, check=False)
            report_path = directory / "confirmation-report.json"
            report = json.loads(report_path.read_text()) if report_path.exists() else None
        return result, report

    def test_complete_plan_reports_twelve_pairs_per_form(self):
        result, report = self.run_report(list(reversed(sample_rows())))
        self.assertEqual(result.returncode, 0, result.stderr)
        for form in FORMS:
            self.assertEqual(report[form]["confirmed_pairs"], 12)
            self.assertEqual(report[form]["upper_95pct_median_paired_ratio"], 0.5)

    def test_missing_pairs_are_invalid(self):
        rows = sample_rows()
        retained = {form: sorted({row["block"] for row in rows if row["form"] == form})[:5] for form in FORMS}
        result, report = self.run_report([row for row in rows if row["block"] in retained[row["form"]]])
        self.assertEqual(result.returncode, 2)
        self.assertIn("missing", result.stderr)
        self.assertIsNone(report)

    def test_duplicate_pair_entry_is_invalid(self):
        rows = sample_rows()
        result, report = self.run_report(rows + [rows[0]])
        self.assertEqual(result.returncode, 2)
        self.assertIn("duplicate", result.stderr)
        self.assertIsNone(report)

    def test_unknown_entries_are_invalid(self):
        rows = sample_rows()
        for field, value in (("block", 24), ("form", "generic"), ("lane", "other")):
            with self.subTest(field=field):
                result, report = self.run_report(rows + [{**rows[0], field: value}])
                self.assertEqual(result.returncode, 2)
                self.assertIn("unplanned", result.stderr)
                self.assertIsNone(report)

    def test_wrong_input_is_invalid(self):
        rows = sample_rows()
        rows[0]["input"] = 1
        result, report = self.run_report(rows)
        self.assertEqual(result.returncode, 2)
        self.assertIn("wrong input", result.stderr)
        self.assertIsNone(report)

    def test_complete_but_unbeneficial_measurement_fails(self):
        rows = sample_rows()
        for row in rows:
            row["completion_ms"] = 4.0
        result, report = self.run_report(rows)
        self.assertEqual(result.returncode, 1)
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

    def test_instance_confirmation_needs_each_attested_window(self):
        rows, calibration = self.instance_confirmation()
        result, report = self.run_report(rows, calibration)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(report), len(GROUPS))
        self.assertTrue(all(case["confirmed_pairs"] == 12 for case in report.values()))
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


if __name__ == "__main__":
    unittest.main()
