"""The measured site's held-out margin evidence and its fit (PQ-87)."""

import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tools.phase7.select_site.margin_evidence import (MARGIN_CONFIDENCE, confirmed, heldout_margin, saving_met,
                                                      sign_test_p)
from tools.phase7.select_site.measurement_plan import (FORMS, GROUPS, INSTANCES, calibration_work_mem,
                                                      configure_site, point_read_spec, with_work_mem)
from tools.phase7.select_site.seal_binding import SCHEMA, binding_digest

SITE = Path(__file__).resolve().parents[2] / "tools/phase7/select_site"
AXES = 22
CLASS_AXIS = 21
STRUCTURE_AXIS = 18
CONCURRENT_AXIS = 9


class MarginEvidenceTest(unittest.TestCase):
    def test_saving_uses_the_product_comparison(self):
        # 30 ms plus 5 percent: a 100 ms native read needs the provider below 65 ms.
        self.assertTrue(saving_met(100.0, 64.999, 30_000_000, 50_000))
        self.assertFalse(saving_met(100.0, 65.0, 30_000_000, 50_000))

    def test_sign_test_boundaries(self):
        self.assertEqual(MARGIN_CONFIDENCE, .95)
        self.assertTrue(confirmed({"pairs": 18, "sign_test_p": sign_test_p(18, 13)}))
        self.assertFalse(confirmed({"pairs": 18, "sign_test_p": sign_test_p(18, 12)}))
        self.assertFalse(confirmed({"pairs": 4, "sign_test_p": sign_test_p(4, 4)}))
        self.assertTrue(confirmed({"pairs": 5, "sign_test_p": sign_test_p(5, 5)}))
        self.assertFalse(confirmed({"pairs": 0, "sign_test_p": sign_test_p(0, 0)}))

    def test_heldout_margin_counts_winning_pairs(self):
        pairs = {block: {"native": {"completion_ms": 100.0}, "adopt": {"completion_ms": 50.0 + block * 10}}
                 for block in range(4)}
        margin = heldout_margin(pairs, "completion_ms", 30_000_000, 50_000)
        self.assertEqual((margin["pairs"], margin["wins"]), (4, 2))


def stage_report(lane, sequence, completion_ms):
    run_ns = int(completion_ms * 1e6) - 1_000_000
    if lane == "native":
        return (f"version=1;run=1;receipt_sequence=0;sqlstate=00000;planner_ns=100000;qualification_ns=260;"
                f"transport_ns=na;provider_ns=na;materialise_ns=na;delivery_ns=50000;first_row_ns={run_ns - 1000};"
                f"run_ns={run_ns}")
    return (f"version=1;run=2;receipt_sequence={sequence};sqlstate=00000;planner_ns=100000;"
            f"qualification_ns=2000000;transport_ns=10000;provider_ns=500000000;materialise_ns=400000000;"
            f"delivery_ns=50000;first_row_ns={run_ns - 1000};run_ns={run_ns}")


def samples(pairs, first_block, native_ms=2000.0, provider_ms=600.0):
    rows = []
    block = first_block
    for instance, form, sessions in GROUPS:
        axes = [1] * AXES
        axes[CLASS_AXIS] = INSTANCES.index(instance) + 2
        axes[STRUCTURE_AXIS] = FORMS.index(form) + 11
        axes[CONCURRENT_AXIS] = sessions
        for index in range(pairs):
            for lane, completion in (("native", native_ms), ("adopt", provider_ms)):
                sequence = 2 * block + 1
                witness = ("PostgreSQL with routing disabled" if lane == "native" else
                           f"sequence={sequence};engine=duckdb;workload={','.join(map(str, axes))}")
                rows.append({"block": block, "instance": instance, "form": form, "sessions": sessions,
                             "lane": lane,
                             "input": (190001, 580001, 840001)[index % 3], "result": ["1"],
                             "first_row_ms": completion - .5, "completion_ms": completion,
                             "witness": witness, "stages": stage_report(lane, sequence, completion)})
            block += 1
    return rows


class FitTest(unittest.TestCase):
    def run_fit(self, training, validation, binding=None, work_mem_kb=4096, configuration=None):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            shutil.copy(SITE / "fixture-windows.h", directory)
            if work_mem_kb != 4096:
                for name in ("fit-protocol.txt", "point-reads.json"):
                    shutil.copy(SITE / name, directory)
                configure_site(directory, str(work_mem_kb))
            if configuration is not None:
                (directory / "profile-configuration.json").write_text(json.dumps(configuration))
            (directory / "training-samples.json").write_text(json.dumps(training))
            (directory / "validation-samples.json").write_text(json.dumps(validation))
            if binding is not None:
                (directory / "seal-binding.json").write_text(json.dumps(binding))
            result = subprocess.run([sys.executable, str(SITE / "fit.py"), str(directory)],
                                    capture_output=True, text=True, check=False)
            calibration = directory / "calibration.json"
            windows = directory / "windows.h"
            outcome = directory / "fit-outcome.json"
            self.last_outcome = json.loads(outcome.read_text()) if outcome.exists() else None
            return (result, json.loads(calibration.read_text()) if calibration.exists() else None,
                    windows.read_text() if windows.exists() else None)

    def test_windows_carry_the_held_out_pairs_that_confirm_the_margin(self):
        result, calibration, windows = self.run_fit(samples(12, 0), samples(18, 1000))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calibration["calibration_inputs"], [190001, 580001, 840001])
        self.assertEqual(calibration["margin_confidence"], MARGIN_CONFIDENCE)
        self.assertEqual(len(calibration["windows"]), len(GROUPS))
        for window in calibration["windows"].values():
            for metric in ("first_row_ms", "completion_ms"):
                self.assertEqual((window["heldout_margin"][metric]["pairs"], window["heldout_margin"][metric]["wins"]),
                                 (18, 18))
            self.assertEqual(window["stages_ms"]["validation"]["adopt"]["qualification_ms"], 2.0)
        self.assertEqual(len(re.findall(r"\.margin_confidence_ppm = 950000,", windows)), len(GROUPS))
        self.assertEqual(len(re.findall(r"\.completion_margin = \{18, 18\},", windows)), len(GROUPS))
        self.assertEqual(len(re.findall(r"\.first_row_margin = \{18, 18\},", windows)), len(GROUPS))

    def test_fit_requires_one_independent_seal_for_both_phases(self):
        binding = {"schema": SCHEMA, "logical_rows": 2100000, "catalog_sha256": "a" * 64}
        binding["binding_sha256"] = binding_digest(binding)
        training, validation = samples(12, 0), samples(18, 1000)
        for row in training + validation:
            row["data_seal"] = binding["binding_sha256"]
        result, calibration, windows = self.run_fit(training, validation, binding)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calibration["data_seal_sha256"], binding["binding_sha256"])
        self.assertIn(f'#define SITE_FITTED_SEAL_ID "{binding["binding_sha256"]}"', windows)
        validation[0]["data_seal"] = "b" * 64
        result, _, windows = self.run_fit(training, validation, binding)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("data seal", result.stderr)
        self.assertIsNone(windows)

    def test_seal_manifest_tampering_fails_the_fit(self):
        binding = {"schema": SCHEMA, "logical_rows": 2100000, "catalog_sha256": "a" * 64}
        binding["binding_sha256"] = binding_digest(binding)
        training, validation = samples(12, 0), samples(18, 1000)
        for row in training + validation:
            row["data_seal"] = binding["binding_sha256"]
        binding["catalog_sha256"] = "b" * 64
        result, _, windows = self.run_fit(training, validation, binding)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("seal identity", result.stderr)
        self.assertIsNone(windows)

    def test_explicit_work_mem_profile_is_bound_to_all_fit_samples(self):
        configuration = {
            "work_mem": ["65536", "kB"], "shared_buffers": ["16384", "8kB"],
            "temp_buffers": ["1024", "8kB"], "hash_mem_multiplier": ["2", None],
            "effective_cache_size": ["524288", "8kB"], "effective_io_concurrency": ["16", None],
            "maintenance_io_concurrency": ["16", None], "io_method": ["worker", None],
            "io_workers": ["3", None],
        }
        training, validation = samples(12, 0), samples(18, 1000)
        for row in training + validation:
            row["postgres_configuration"] = configuration.copy()
            row["plan_class"] = ({"kind": "literal"} if row["form"] == "literal" else
                                 {"kind": "custom_bind", "generic_plans": 0,
                                  "custom_plans": 1 if row["instance"] == "fresh" else 2})
        result, calibration, windows = self.run_fit(training, validation, work_mem_kb=65536,
                                                    configuration=configuration)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calibration_work_mem(calibration), 65536)
        self.assertEqual(calibration["postgres_configuration"], configuration)
        self.assertIn("#define SITE_WORK_MEM 65536", windows)
        self.assertEqual(with_work_mem(("work_mem='4MB'", "jit=off"), calibration_work_mem(calibration)),
                         ("work_mem='64MB'", "jit=off"))
        original = json.loads((SITE / "point-reads.json").read_text())
        variant = point_read_spec(original, 65536)
        self.assertEqual(variant["limits"], original["limits"])
        self.assertIn("work_mem 64 MB", variant["method"]["settings"])
        validation[0]["postgres_configuration"] = {**configuration, "work_mem": ["4096", "kB"]}
        result, calibration, windows = self.run_fit(training, validation, work_mem_kb=65536,
                                                    configuration=configuration)
        self.assertNotEqual(result.returncode, 0)
        self.assertIsNone(calibration)
        self.assertIsNone(windows)

    def test_every_sample_needs_its_stage_report(self):
        validation = samples(18, 1000)
        del validation[5]["stages"]
        result, calibration, windows = self.run_fit(samples(12, 0), validation)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("stage report", result.stderr)
        self.assertIsNone(windows)

    def test_held_out_pairs_without_the_saving_fail_the_fit(self):
        # The providers of the held-out pairs are as slow as the native plan: coverage fails before the margin.
        result, calibration, windows = self.run_fit(samples(12, 0), samples(18, 1000, provider_ms=1990.0))
        self.assertNotEqual(result.returncode, 0)
        self.assertIsNone(windows)
        self.assertIsNone(calibration)
        self.assertEqual(self.last_outcome["status"], "PERFORMANCE_FAIL")
        self.assertEqual(len(self.last_outcome["diagnostic_windows"]), len(GROUPS))
        self.assertTrue(any(v["criterion"] == "validation_coverage" for v in self.last_outcome["violations"]))


if __name__ == "__main__":
    unittest.main()
