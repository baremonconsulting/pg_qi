"""The measured site's session-load dimension (PQ-88)."""

import json
import random
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path

from tools.phase7.qib06 import report as pilot
from tools.phase7.select_site import measurement_plan as plan

SITE = Path(__file__).resolve().parents[2] / "tools/phase7/select_site"
AXES = 22
CONCURRENT_AXIS = 9
STRUCTURE_AXIS = 18
CLASS_AXIS = 21
FOUR_CPUS = (1, 3, 5, 7)
FIVE_CPUS = FOUR_CPUS + (9,)


def stage_report(lane, sequence, completion_ms):
    run_ns = int(completion_ms * 1e6) - 1_000_000
    if lane == "native":
        return (f"version=1;run=1;receipt_sequence=0;sqlstate=00000;planner_ns=100000;qualification_ns=260;"
                f"transport_ns=na;provider_ns=na;materialise_ns=na;delivery_ns=50000;first_row_ns={run_ns - 1000};"
                f"run_ns={run_ns}")
    return (f"version=1;run=2;receipt_sequence={sequence};sqlstate=00000;planner_ns=100000;"
            f"qualification_ns=2000000;transport_ns=10000;provider_ns=500000000;materialise_ns=400000000;"
            f"delivery_ns=50000;first_row_ns={run_ns - 1000};run_ns={run_ns}")


def samples(pairs, first_block, attested=None, *, affinity=None):
    """Paired rows for eligible groups; `attested` overrides the concurrency the site reports."""
    rows = []
    block = first_block
    for instance, form, sessions in plan.measurement_groups(affinity):
        axes = [1] * AXES
        axes[CLASS_AXIS] = plan.INSTANCES.index(instance) + 2
        axes[STRUCTURE_AXIS] = plan.FORMS.index(form) + 11
        axes[CONCURRENT_AXIS] = sessions if attested is None else attested
        for index in range(pairs):
            for lane, completion in (("native", 2000.0 + 400 * (sessions > 1)), ("adopt", 600.0)):
                sequence = 2 * block + 1
                witness = ("PostgreSQL with routing disabled" if lane == "native" else
                           f"sequence={sequence};engine=duckdb;workload={','.join(map(str, axes))}")
                row = {"block": block, "instance": instance, "form": form, "sessions": sessions,
                       "lane": lane, "input": (190001, 580001, 840001)[index % 3], "result": ["1"],
                       "first_row_ms": completion - .5, "completion_ms": completion,
                       "witness": witness, "stages": stage_report(lane, sequence, completion)}
                if affinity is not None:
                    row["cpu_affinity"] = list(affinity)
                rows.append(row)
            block += 1
    return rows


class SessionPlanTest(unittest.TestCase):
    def test_grouped_pairs_keep_complete_result_identity(self):
        descriptor = plan.expected_grouped_descriptor()
        reference = {"family": "grouped", "block": 0, "input": 375001, "form": "literal", "cohort": "low",
                     "instance": "fresh", "sessions": 1, "descriptor": descriptor,
                     "result": {"row_count": 65537, "rows_sha256": "a" * 64, "sqlstate": "00000",
                                "transaction": "I", "command_tag": "SELECT 65537"}}
        native = {**reference, "lane": "native"}
        adopt = {**reference, "lane": "adopt"}
        self.assertEqual(plan.sample_family([native, adopt]), "grouped")
        self.assertEqual(plan.grouped_descriptor([native, adopt]), descriptor)
        for field, value in (("rows_sha256", "b" * 64), ("rows_sha256", "x" * 64), ("row_count", 0),
                             ("row_count", 65538), ("sqlstate", "22000"), ("transaction", "T"),
                             ("command_tag", "SELECT 1")):
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                plan.grouped_descriptor([native, {**adopt, "result": {**reference["result"], field: value}}])
        for field, value in (("descriptor", [["bucket", 23, -1, 0]]), ("cohort", "high"), ("input", 580001)):
            with self.subTest(field=field), self.assertRaises(ValueError):
                plan.grouped_descriptor([native, {**adopt, field: value}])
        with self.assertRaises(ValueError):
            plan.sample_family([native, {**adopt, "family": "triple"}])

    def test_grouped_cohorts_have_independent_frozen_pairs(self):
        from scripts.beta.monitored_evidence import frozen_pairs

        phases = frozen_pairs(list(FOUR_CPUS), "grouped")
        self.assertEqual({phase: len(blocks) for phase, blocks in phases.items()},
                         {"training": 144, "validation": 216, "confirmation": 144})
        values = {phase: {block["input"] for block in blocks} for phase, blocks in phases.items()}
        self.assertEqual(values["confirmation"], {385001, 392001, 710001, 718001})
        self.assertFalse(values["training"] & values["validation"])
        self.assertFalse((values["training"] | values["validation"]) & values["confirmation"])
        for phase, blocks in phases.items():
            self.assertEqual({block["cohort"] for block in blocks}, set(plan.GROUPED_COHORTS))
            for block in blocks:
                self.assertIn(block["input"], plan.GROUPED_COHORTS[block["cohort"]][phase])

    def test_four_session_groups_cover_the_creating_and_reusing_classes(self):
        self.assertEqual(plan.PROFILE_SCHEMA, "pg_qi.select_site.v4")
        self.assertEqual(sorted(plan.SESSIONS), [1, 4])
        expected = {(instance, form, 1) for instance in plan.INSTANCES for form in plan.FORMS}
        expected |= {(instance, form, 4) for instance in ("fresh", "reused") for form in plan.FORMS}
        self.assertEqual(set(plan.GROUPS), expected)
        self.assertEqual(len(plan.GROUPS), len(expected))

    def test_every_group_gets_every_value_and_repeat(self):
        rows = list(plan.instance_plan((1, 2, 3), 4, random.Random(7)))
        self.assertTrue(all(len(row) == 5 and sorted(row[4]) == sorted(plan.LANES) for row in rows))
        counts = Counter(row[:3] for row in rows)
        self.assertEqual(set(counts), set(plan.GROUPS))
        self.assertTrue(all(count == 12 for count in counts.values()))
        self.assertEqual(plan.group_name("bind", "reused", 4), "bind-reused-4s")

    def test_cpu_affinity_filters_the_randomized_pair_and_lane_order(self):
        single_session = tuple(group for group in plan.GROUPS if group[2] == 1)
        self.assertEqual(len(single_session), 6)
        self.assertEqual(tuple(plan.measurement_groups(FOUR_CPUS)), single_session)
        self.assertEqual(tuple(plan.measurement_groups(FIVE_CPUS)), plan.GROUPS)
        self.assertEqual(tuple(plan.measurement_groups(tuple(range(8)))), plan.GROUPS)

        values, repeats, seed = (1, 2, 3), 4, 7
        full = list(plan.instance_plan(values, repeats, random.Random(seed)))
        selected = list(plan.instance_plan(values, repeats, random.Random(seed), affinity=FOUR_CPUS))
        self.assertEqual(selected, [row for row in full if row[2] == 1])
        self.assertEqual(Counter(row[:3] for row in selected), {group: 12 for group in single_session})
        self.assertEqual(list(plan.instance_plan(values, repeats, random.Random(seed), affinity=FIVE_CPUS)), full)


class SessionFitTest(unittest.TestCase):
    def run_fit(self, training, validation):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            shutil.copy(SITE / "fixture-windows.h", directory)
            (directory / "training-samples.json").write_text(json.dumps(training))
            (directory / "validation-samples.json").write_text(json.dumps(validation))
            result = subprocess.run([sys.executable, str(SITE / "fit.py"), str(directory)],
                                    capture_output=True, text=True, check=False)
            calibration = directory / "calibration.json"
            windows = directory / "windows.h"
            return (result, json.loads(calibration.read_text()) if calibration.exists() else None,
                    windows.read_text() if windows.exists() else None)

    def test_each_group_gets_a_window_for_its_attested_load(self):
        result, calibration, windows = self.run_fit(samples(12, 0), samples(18, 1000))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("cpu_affinity", calibration)
        self.assertEqual(len(calibration["windows"]), len(plan.GROUPS))
        suffix = calibration["sample_sha256"][:16]
        for instance, form, sessions in plan.GROUPS:
            window = calibration["windows"][f"{form}-{instance}-{sessions}s-{suffix}"]
            self.assertEqual((window["instance"], window["form"], window["sessions"]), (instance, form, sessions))
            self.assertEqual(window["lower"][CONCURRENT_AXIS], sessions)
            self.assertEqual(window["upper"][CONCURRENT_AXIS], sessions)
        self.assertIn("#define SITE_MAX_CONNECTIONS 5", windows)

    def test_a_sample_must_attest_the_load_of_its_group(self):
        result, calibration, windows = self.run_fit(samples(12, 0, attested=2), samples(18, 1000))
        self.assertNotEqual(result.returncode, 0)
        self.assertIsNone(windows)

    def test_fit_freezes_the_measured_affinity_and_fits_only_eligible_groups(self):
        for affinity, session_counts in ((FOUR_CPUS, {1}), (FIVE_CPUS, {1, 4})):
            with self.subTest(cpu_count=len(affinity)):
                result, calibration, windows = self.run_fit(samples(12, 0, affinity=affinity),
                                                             samples(18, 1000, affinity=affinity))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(calibration["cpu_affinity"], list(affinity))
                expected = {group for group in plan.GROUPS if group[2] in session_counts}
                observed = {(row["instance"], row["form"], row["sessions"])
                            for row in calibration["windows"].values()}
                self.assertEqual(observed, expected)
                self.assertEqual(len(calibration["windows"]), len(expected))
                self.assertIn("#define SITE_MAX_CONNECTIONS 5", windows)
                self.assertIn("#define SITE_CPU_AFFINITY {" + ", ".join(map(str, affinity)) + "}", windows)

    def test_fit_rejects_lost_mixed_or_different_affinity(self):
        for error in ("untagged training", "untagged validation", "partly untagged", "mixed CPU IDs",
                      "different CPU IDs"):
            with self.subTest(error=error):
                # All ten groups remain eligible in both sets. A count check alone would miss these errors.
                training_affinity = None if error == "untagged training" else FIVE_CPUS
                validation_affinity = None if error == "untagged validation" else FIVE_CPUS
                if error == "different CPU IDs":
                    validation_affinity = FOUR_CPUS + (11,)
                training = samples(12, 0, affinity=training_affinity)
                validation = samples(18, 1000, affinity=validation_affinity)
                if error == "partly untagged":
                    del training[0]["cpu_affinity"]
                elif error == "mixed CPU IDs":
                    training[0]["cpu_affinity"] = list(FOUR_CPUS + (11,))
                result, calibration, windows = self.run_fit(training, validation)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("affinity", result.stderr.lower())
                self.assertIsNone(calibration)
                self.assertIsNone(windows)

    def test_fit_rejects_samples_from_ineligible_groups(self):
        training = samples(12, 0, affinity=FOUR_CPUS)
        validation = samples(18, 1000, affinity=FOUR_CPUS)
        extra = [{**row, "cpu_affinity": list(FOUR_CPUS)} for row in samples(1, 2000, affinity=FIVE_CPUS)
                 if row["sessions"] == 4]
        invalid_submissions = (("training", training + extra, validation),
                               ("validation", training, validation + extra))
        for phase, supplied_training, supplied_validation in invalid_submissions:
            with self.subTest(phase=phase):
                result, calibration, windows = self.run_fit(supplied_training, supplied_validation)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"{phase} sample groups do not match", result.stderr)
                self.assertIsNone(calibration)
                self.assertIsNone(windows)


class SessionReceiptTest(unittest.TestCase):
    def calibration(self):
        suffix = "0" * 16
        windows = {}
        for instance, form, sessions in plan.GROUPS:
            axes = [1] * AXES
            axes[CONCURRENT_AXIS] = sessions
            windows[f"{form}-{instance}-{sessions}s-{suffix}"] = {
                "form": form, "instance": instance, "sessions": sessions, "lower": axes, "upper": axes}
        return {"schema": plan.PROFILE_SCHEMA, "sample_sha256": "0" * 64,
                "axes": ["axis"] * CONCURRENT_AXIS + ["concurrent_queries"] + ["axis"] * (AXES - CONCURRENT_AXIS - 1),
                "windows": windows}

    def receipt(self, profile, concurrent):
        axes = [1] * AXES
        axes[CONCURRENT_AXIS] = concurrent
        return {"engine": "duckdb", "profile": profile, "provider": "pg_duckdb", "eligible": "pass", "safe": "pass",
                "beneficial": "pass", "reason": "selected", "provider_scans": "1", "sequence": "7",
                "workload": ",".join(map(str, axes))}

    def test_a_four_session_delegation_is_proved_by_its_four_session_window(self):
        calibration = self.calibration()
        request = {"kind": "analytic_literal"}
        proved = pilot.check_receipt("qualified", 4, request, self.receipt("literal-reused-4s-" + "0" * 16, 4),
                                     calibration)
        self.assertEqual(proved, (True, False))
        wrong = pilot.check_receipt("qualified", 4, request, self.receipt("literal-reused-1s-" + "0" * 16, 4),
                                    calibration)
        self.assertEqual(wrong, (True, True))


if __name__ == "__main__":
    unittest.main()
