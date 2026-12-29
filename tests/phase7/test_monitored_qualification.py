"""Regressions for prospective qualification, single-attempt accounting and evidence."""

import argparse
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.beta import monitored_qualification as protocol
from scripts.beta.monitored_evidence import (PROFILES, frozen_pairs, phase_events, point_delegations,
                                             point_read_layout, verify_phase_binaries)


class MonitoredQualificationTest(unittest.TestCase):
    def test_point_read_attribution_cannot_infer_native_from_missing_engine(self):
        native = "engine=postgresql;reason=uncalibrated;proposals=None"
        delegated = "engine=duckdb;reason=selected;proposals=1"
        self.assertEqual(point_delegations({native: 2}, 2), 0)
        self.assertEqual(point_delegations({native: 1, delegated: 1}, 2), 1)
        with self.assertRaisesRegex(ValueError, "unattributed point-read decisions"):
            point_delegations({"engine=None;reason=None;proposals=None": 2}, 2)

    def test_collecting_phases_require_the_measured_site_binary(self):
        names = ("postgres", "pg_qi.so", "pg_duckdb.so", "libduckdb.so", "pg_stat_statements.so")
        plan = {"installed_binaries": dict.fromkeys(names, "1" * 64)}
        with tempfile.TemporaryDirectory() as temp:
            site = Path(temp)
            for phase in ("training", "validation"):
                path = site / f"{phase}-binaries.sha256"
                text = "".join(f"{'1' * 64}  {name}\n" for name in names)
                path.write_text(text)
                with self.assertRaisesRegex(ValueError, "incomplete or invalid measured binary identities"):
                    verify_phase_binaries(site, phase, plan)
                path.write_text(text + f"{'2' * 64}  qi_measured_site.so\n")
                verify_phase_binaries(site, phase, plan)

    def test_point_read_baseline_label_preserves_historical_evidence(self):
        legacy_lanes, legacy_comparisons = point_read_layout({}, {})
        self.assertEqual(legacy_lanes, ("native", "observing", "routed"))
        self.assertEqual(legacy_comparisons["overhead"], ("routed", "native"))
        comparison = {"scope": "incremental_loaded_stack", "baseline_lane": "loaded_off"}
        lanes, comparisons = point_read_layout({"comparison": comparison}, {"comparison": comparison})
        self.assertEqual(lanes, ("loaded_off", "observing", "routed"))
        self.assertEqual(comparisons["overhead"], ("routed", "loaded_off"))
        self.assertEqual(comparisons["observing_over_loaded_off"], ("observing", "loaded_off"))
        with self.assertRaisesRegex(ValueError, "comparison scope"):
            point_read_layout({"comparison": comparison}, {"comparison": {**comparison, "scope": "stock"}})

    def test_frozen_plan_preserves_separate_inputs_and_spare_cpu_groups(self):
        four = frozen_pairs([0, 1, 2, 3])
        five = frozen_pairs([0, 1, 2, 3, 4])
        self.assertEqual({phase: len(blocks) for phase, blocks in four.items()},
                         {"training": 72, "validation": 108, "confirmation": 72})
        self.assertEqual({phase: len(blocks) for phase, blocks in five.items()},
                         {"training": 120, "validation": 180, "confirmation": 120})
        for phase in four:
            self.assertEqual([dict(pair, block=i) for i, pair in enumerate(
                row for row in five[phase] if row["sessions"] == 1)], four[phase])
        fitted = {pair["input"] for phase in ("training", "validation") for pair in four[phase]}
        self.assertTrue(fitted.isdisjoint(pair["input"] for pair in four["confirmation"]))

    def test_phase_ledger_cannot_relabel_retry_or_post_failure_steps(self):
        with tempfile.TemporaryDirectory() as temp:
            ledger = Path(temp) / "qualification-phases.tsv"
            header = "phase\tevent\tutc\texit\n"
            lifecycle = "lifecycle\tstart\ta\t\nlifecycle\tend\tb\t0\n"
            failed = "training\tstart\tc\t\ntraining\tend\td\t1\n"
            ledger.write_text(header + lifecycle + failed)
            self.assertEqual(phase_events(ledger), ({"lifecycle": 0, "training": 1}, None))
            for extra in ("training\tstart\te\t\n", "validation\tstart\te\t\n"):
                ledger.write_text(header + lifecycle + failed + extra)
                with self.assertRaisesRegex(ValueError, "after a terminal failure"):
                    phase_events(ledger)
            ledger.write_text(header + lifecycle + "training\tstart\tc\t\n")
            self.assertEqual(phase_events(ledger), ({"lifecycle": 0}, "training"))

    def test_plan_checksum_is_checked_before_interpreting_it(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            (path / "plan.json").write_text('{}\n')
            (path / "plan.sha256").write_text('0' * 64 + '\n')
            with self.assertRaisesRegex(ValueError, "frozen plan checksum"):
                protocol.read_plan(path, '0' * 64)

    def test_execution_environment_excludes_caller_overrides(self):
        manifest = {"postgres_build_identity": "pg-build", "pg_duckdb_cc": "clang-18", "pg_duckdb_cxx": "clang++-18"}
        overrides = {"PATH": "/bin", "PGHOST": "elsewhere", "PGQI_GATE_PAIRS": "1", "PGQI_LIFECYCLE_ITERATIONS": "1",
                     "PYTHONPATH": "/other", "PG_CFLAGS": "-fsanitize=undefined", "BETA_MEASURE": "1"}
        with patch.dict(os.environ, overrides, clear=True):
            env = protocol.run_environment(Path("/build"), manifest, "a" * 40)
        self.assertEqual(env["PATH"], "/bin")
        self.assertEqual(env["PGQI_GATE_PAIRS"], "8")
        self.assertEqual(env["PGQI_LIFECYCLE_ITERATIONS"], "30")
        self.assertEqual(env["BETA_MEASURE"], "0")
        self.assertTrue(all(name not in env for name in ("PGHOST", "PYTHONPATH", "PG_CFLAGS")))

    def run_mock(self, root, outcomes, infra_profile=None):
        (root / "plan.json").write_text('{}\n')
        args = argparse.Namespace(directory=root, plan_sha256='0' * 64)
        plan = {"revision": 'a' * 40, "environment": {"boot_id": "test"},
                "continue_after": ["PASS", "PERFORMANCE_FAIL"]}
        functional = {"status": "PASS", "exit": 0}
        profile_calls = []

        def preflight(directory, value, check_space=True):
            if check_space and infra_profile is not None and len(profile_calls) == infra_profile:
                raise ValueError("temporary reservation below the frozen disk minimum")
            return root / "build", {}

        def attempt(directory, value, profile, build, env):
            profile_calls.append(profile)
            return {"profile": profile, "attempt": 1, "status": outcomes[profile], "reason": "test outcome"}

        with patch.object(protocol, "read_plan", return_value=plan), patch.object(protocol, "preflight", side_effect=preflight), \
                patch.object(protocol, "functional", return_value=functional), patch.object(protocol, "run_attempt", side_effect=attempt):
            code = protocol.run(args)
            calls_before = list(profile_calls)
            with self.assertRaises(FileExistsError):
                protocol.run(args)
            self.assertEqual(profile_calls, calls_before)
        return code, json.loads((root / "result.json").read_text()), profile_calls

    def test_valid_performance_failure_is_retained_and_other_profiles_run_once(self):
        with tempfile.TemporaryDirectory() as temp:
            outcomes = dict.fromkeys(PROFILES, "PASS")
            outcomes["top-off"] = "PERFORMANCE_FAIL"
            code, result, calls = self.run_mock(Path(temp), outcomes)
            self.assertEqual(code, 1)
            self.assertEqual(result["status"], "FAIL")
            self.assertEqual(calls, list(PROFILES))
            self.assertEqual(result["profiles"]["top-off"]["status"], "PERFORMANCE_FAIL")

    def test_correctness_failure_stops_subsequent_profile_attempts(self):
        with tempfile.TemporaryDirectory() as temp:
            outcomes = dict.fromkeys(PROFILES, "PASS")
            outcomes["top-on"] = "GATE_FAIL"
            code, result, calls = self.run_mock(Path(temp), outcomes)
            self.assertEqual(code, 1)
            self.assertEqual(calls, ["top-off", "top-on"])
            self.assertEqual(result["profiles"]["all-off"]["status"], "NOT_RUN")
            self.assertEqual(result["profiles"]["all-on"]["attempt"], 0)

    def test_pre_attempt_infrastructure_failure_consumes_no_valid_attempt(self):
        with tempfile.TemporaryDirectory() as temp:
            code, result, calls = self.run_mock(Path(temp), dict.fromkeys(PROFILES, "PASS"), infra_profile=1)
            self.assertEqual(code, 2)
            self.assertEqual(calls, ["top-off"])
            self.assertEqual(result["profiles"]["top-on"]["status"], "INFRA_INVALID")
            self.assertEqual(result["profiles"]["top-on"]["attempt"], 0)
            self.assertEqual(result["profiles"]["all-off"]["status"], "NOT_RUN")

    def test_preparation_error_retains_attempt_and_does_not_infer_retryable_infrastructure(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "plan.json").write_text('{}\n')
            (root / "attempts").mkdir()
            with patch.object(protocol, "capture", return_value=127) as capture:
                result = protocol.run_attempt(root, {"revision": 'a' * 40}, "top-off", root,
                                              {"PG_DUCKDB_SOURCE": str(root)})
            self.assertEqual(capture.call_count, 1)
            self.assertEqual(result["status"], "UNQUALIFIED_ERROR")
            self.assertEqual(result["attempt"], 1)
            self.assertEqual(result["prepare_exit"], 127)
            self.assertTrue((root / "attempts/top-off/result.json").is_file())

    def test_bundle_retains_partial_samples_and_unusual_evidence_suffixes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            site = root / "attempts/top-off/perf/b.test"
            paths = [site / "training-progress.jsonl", site / "fit.log", site / "settings.tsv.settings",
                     site / "bench/data/PG_VERSION", site / "bench/data/base/1/10", site / "replacement.test/bin/postgres",
                     site / "variant/pg_duckdb.so", site / "variant/build.log", site / "variant/src/a.cpp"]
            for path in paths:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("evidence")
            files, exclusions = protocol.evidence_paths(root)
            self.assertEqual(set(files), {str(path.relative_to(root)) for path in paths[:3] + paths[6:8]})
            self.assertTrue(any("working data" in item["reason"] for item in exclusions))
            self.assertTrue(any("variant build tree" in item["reason"] for item in exclusions))


if __name__ == "__main__":
    unittest.main()
