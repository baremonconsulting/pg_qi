import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tools.phase7.select_site.measurement_plan import FORMS, INSTANCES, PROFILE_SCHEMA, confirmation_plan, instance_confirmation_plan


REPORT = Path(__file__).resolve().parents[2] / "tools/phase7/select_site/report.py"
HASH = "0" * 64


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

    def test_instance_confirmation_needs_each_attested_window(self):
        windows = {}
        rows = []
        for block, (instance, form, value, lanes) in enumerate(instance_confirmation_plan()):
            identity = INSTANCES.index(instance) + 1
            name = f"{form}-{instance}-{HASH[:16]}"
            windows[name] = {"form": form, "instance": instance, "lower": [identity], "upper": [identity],
                             "latency": {"completion_ms": [0, 8000000, 0, 8000000]}}
            for lane in lanes:
                rows.append(dict(block=block, instance=instance, form=form, lane=lane, input=value,
                                 result=["1"], cache_ppm=1000000, parse_ms=0.1,
                                 completion_ms=4.0 if lane == "native" else 2.0,
                                 witness=f"engine=duckdb;provider_scans=1;profile={name};workload={identity}"))
        calibration = {"schema": PROFILE_SCHEMA, "sample_sha256": HASH, "windows": windows}
        result, report = self.run_report(rows, calibration)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(report), 6)
        self.assertTrue(all(case["confirmed_pairs"] == 12 for case in report.values()))
        wrong = next(row for row in rows if row["instance"] == "reused" and row["lane"] == "adopt")
        wrong["witness"] = wrong["witness"].replace("-reused-", "-fresh-")
        result, report = self.run_report(rows, calibration)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("wrong profile", result.stderr)
        self.assertIsNone(report)


if __name__ == "__main__":
    unittest.main()
