import copy
import unittest

from tools.phase7 import qualified_differential as suite
from tools.phase7 import qualified_grouped_differential as grouped
from tools.phase7.qib06 import run
from tools.phase7.select_site.measurement_plan import CONFIRMATION_VALUES, PROFILE_SCHEMA
from tools.phase7.select_site.measurement_plan import expected_grouped_descriptor


REVISION = "1" * 40
DIGEST = "2" * 64
SEAL = "3" * 64


def calibration():
    return {"schema": PROFILE_SCHEMA, "sample_sha256": DIGEST, "data_seal_sha256": SEAL, "cpu_affinity": [0, 1],
            "axes": ["concurrent_queries"], "windows": {
                f"{form}-fresh-1s-{DIGEST[:16]}": {"form": form, "instance": "fresh", "sessions": 1,
                                                    "lower": [1], "upper": [1]}
                for form in ("literal", "bind")}}


def lane(case, mode):
    settings = {"pg_qi.enabled": "on", "pg_qi.routing_mode": mode, "duckdb.force_execution": "off",
                "duckdb.log_pg_explain": "on", "pg_qi.qualified_evidence_version": "1", "qi_select_test.data_seal": SEAL,
                "qi_select_test.connections": "1", "plan_cache_mode": case.plan,
                "default_transaction_read_only": "on" if case.read_only else "off"}
    success = case.sqlstate == "00000"
    result = {"sqlstate": case.sqlstate, "transaction": "I",
              "types": ([["count", 20, -1, case.output_format]] * 7 + [["amount", 1700, -1, case.output_format]])
              if success else None,
              "rows": [["31"] * 7 + [case.amount.encode().hex() if case.output_format == 0 else "31"]] if success else [],
              "row_count": int(success), "commands": ["SELECT 1"] if success else []}
    receipt, scans = "none", []
    if mode == "qualified" and case.expected == "selected":
        invocation = "simple" if case.form == "literal" else "custom_bind"
        receipt = (f"sequence=1;engine=duckdb;eligible=pass;safe=pass;beneficial=pass;provider_scans=1;reason=selected;"
                   f"delivery=materialized;proposals=1;invocation={invocation};protocol=text;provider=pg_duckdb;"
                   f"plan=2;profile={case.form}-fresh-1s-{DIGEST[:16]};workload=1")
        predicate = str(case.threshold) if case.form == "literal" else f"'{case.threshold}'::bigint"
        scans = ["(PGDuckDB/PostgresTableReader)\nQUERY: SELECT x FROM public.comparison_heap\nEXECUTING:\n"
                 f"Seq Scan on comparison_heap\n  Filter: (id >= {predicate})"]
    elif mode == "qualified" and case.expected == "refused":
        receipt = ("not_observed;reason=uncalibrated;engine=postgresql" if case.reason == "uncalibrated" else
                   f"sequence=1;engine=postgresql;reason={case.reason};provider_scans=0")
    return {"settings": settings, "backend_pid": 123, "cpu_affinity": [0, 1], "capacity_before": "free",
            "capacity_after": "free", "receipt_before": "none", "receipt": receipt, "recovery": None if success else "1",
            "result": result, "scan_notices": scans}


def document():
    cases = suite.cases()
    return {"schema": suite.SCHEMA, "revision": REVISION, "data_seal": SEAL, "calibration_sha256": DIGEST,
            "corpus": [case.spec() for case in cases],
            "cases": [{"case": case.name, "native": lane(case, "off"), "qualified": lane(case, "qualified")} for case in cases]}


class QualifiedDifferentialTest(unittest.TestCase):
    def check(self, data):
        return suite.verify(data, calibration(), DIGEST, REVISION)

    def test_seeded_corpus_frozen_separate_from_fit_and_confirmation(self):
        accepted = [case for case in suite.cases() if case.expected == "selected"]
        self.assertEqual(len(accepted), 6)
        self.assertEqual(suite.cases(), suite.cases())
        self.assertTrue({case.threshold for case in accepted}.isdisjoint({190001, run.SMOKE_THRESHOLD, 840001,
                                                                           *CONFIRMATION_VALUES}))
        self.assertEqual({case.form for case in accepted}, {"literal", "bind"})
        self.assertEqual(len({case.amount for case in accepted}), 3)

    def test_actual_delegation_and_refusal_coverage(self):
        report = self.check(document())
        self.assertEqual(report["accepted_by_form"], {"literal": 3, "bind": 3})
        self.assertEqual(report["provider_scans"], 6)
        self.assertEqual(report["refusals_by_reason"], {"uncalibrated": 1, "site_scope": 2})
        self.assertEqual(report["input_errors_by_sqlstate"], {"22P02": 1})

    def test_zero_actual_delegation_fails_even_with_identical_rows(self):
        data = document()
        for record in data["cases"][:6]:
            record["qualified"]["receipt"] = "sequence=1;engine=postgresql;reason=profile_unknown;provider_scans=0"
            record["qualified"]["scan_notices"] = []
        with self.assertRaisesRegex(ValueError, "missing accepted fitted delegation"):
            self.check(data)

    def test_expected_route_requires_current_receipt_and_independent_scan(self):
        for field, value in (("receipt", "none"), ("scan_notices", []), ("receipt_before", document()["cases"][0]["qualified"]["receipt"])):
            with self.subTest(field=field):
                data = document()
                data["cases"][0]["qualified"][field] = value
                with self.assertRaises(ValueError):
                    self.check(data)
        data = document()
        routed = data["cases"][0]["qualified"]
        routed["receipt"] = routed["receipt"].replace("provider_scans=1", "provider_scans=0")
        with self.assertRaisesRegex(ValueError, "missing accepted fitted delegation"):
            self.check(data)

    def test_wrong_filter_or_numeric_projection_is_rejected_even_with_native_parity(self):
        data = document()
        case = suite.cases()[0]
        notices = data["cases"][0]["qualified"]["scan_notices"]
        notices[0] = notices[0].replace(str(case.threshold), str(case.threshold + 1))
        with self.assertRaisesRegex(ValueError, "different range"):
            self.check(data)
        data = document()
        for mode in ("native", "qualified"):
            data["cases"][0][mode]["result"]["rows"][0][-1] = "30"
        with self.assertRaisesRegex(ValueError, "numeric projection"):
            self.check(data)

    def test_value_type_and_error_parity_are_mandatory(self):
        for key, value in (("rows", [["32"] * 8]), ("types", [["amount", 25, -1, 0]]), ("sqlstate", "22003"),
                           ("transaction", "E"), ("commands", [])):
            with self.subTest(field=key):
                data = document()
                data["cases"][0]["qualified"]["result"][key] = value
                with self.assertRaises(ValueError):
                    self.check(data)
        data = document()
        data["cases"][-1]["qualified"]["result"]["sqlstate"] = "00000"
        with self.assertRaises(ValueError):
            self.check(data)

    def test_rejects_forced_execution_or_scan_despite_refusal(self):
        data = document()
        data["cases"][0]["native"]["settings"]["duckdb.force_execution"] = "on"
        with self.assertRaisesRegex(ValueError, "settings differ"):
            self.check(data)
        data = document()
        data["cases"][6]["qualified"]["scan_notices"] = copy.deepcopy(data["cases"][0]["qualified"]["scan_notices"])
        with self.assertRaisesRegex(ValueError, "provider scanned despite refusal"):
            self.check(data)

    def test_missing_cases_and_wrong_calibration_are_rejected(self):
        data = document()
        data["cases"].pop()
        with self.assertRaisesRegex(ValueError, "missing, duplicate or reordered"):
            self.check(data)
        data = document()
        data["calibration_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "wrong differential evidence identity"):
            self.check(data)


class GroupedRefusalTest(unittest.TestCase):
    def test_exact_uncalibrated_receipt_requires_outside_native_estimates(self):
        fitted = {"cpu_affinity": [0, 1], "data_seal_sha256": SEAL,
                  "axes": ["native_startup_cost", "native_total_cost", "native_rows"],
                  "windows": {"low": {"lower": [4000, 4500, 60], "upper": [6000, 6500, 80]},
                              "high": {"lower": [9000, 9500, 60], "upper": [11000, 11500, 80]}}}
        plan = {"Node Type": "Aggregate", "Startup Cost": 7.0, "Total Cost": 7.5, "Plan Rows": 70}
        case = next(case for case in grouped.cases() if case.name == "uncalibrated-region")
        result = {"sqlstate": "00000", "transaction": "I", "types": expected_grouped_descriptor(),
                  "row_count": 70, "rows_sha256": "a" * 64, "commands": ["SELECT 70"]}
        observed = {"settings": {"pg_qi.enabled": "on", "pg_qi.routing_mode": "qualified",
                                  "duckdb.force_execution": "off", "duckdb.log_pg_explain": "on",
                                  "pg_qi.qualified_evidence_version": "1", "qi_select_test.data_seal": SEAL,
                                  "qi_select_test.connections": "1", "plan_cache_mode": case.plan,
                                  "default_transaction_read_only": "on"},
                    "backend_pid": 1, "cpu_affinity": [0, 1], "capacity_before": "free", "capacity_after": "free",
                    "receipt_before": "none", "receipt": grouped.UNCALIBRATED, "result": result,
                    "recovery": None, "scan_notices": []}
        self.assertEqual(grouped.verify_lane(case, observed, "qualified", fitted, plan), 0)
        with self.assertRaisesRegex(ValueError, "outside every fitted window"):
            grouped.verify_lane(case, observed, "qualified", fitted,
                                {**plan, "Startup Cost": 6.0, "Total Cost": 6.5})
        with self.assertRaisesRegex(ValueError, "expected an uncalibrated native plan"):
            grouped.verify_lane(case, {**observed, "receipt": "engine=postgresql;reason=site_scope;sequence=1;proposals=0;provider_scans=0"},
                                "qualified", fitted, plan)
        with self.assertRaisesRegex(ValueError, "provider scanned despite refusal"):
            grouped.verify_lane(case, {**observed, "scan_notices": ["unexpected scan"]}, "qualified", fitted, plan)
