#!/usr/bin/env python3
"""Synthetic, independently labelled capture records for the offline trace tool."""

import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.phase7.test_composite_snapshot import COMPLETE
from tools.phase7.execution_trace import EXECUTION_FIELDS, EXECUTION_KEY, build_trace, read_execution


ROOT = Path(__file__).resolve().parents[2]
IDENTITY = {"cid": "0123456789abcdef0123456789abcdef", "g": "1", "e": "1"}
STAGES = ("planner_ns", "qualification_ns", "transport_ns", "provider_ns",
          "materialise_ns", "delivery_ns", "first_row_ns", "run_ns")


def capture(reason="selected"):
    """Make independently tagged synthetic records; this is not a live capture."""
    provider_work = reason in {"selected", "resource_completion", "source_data", "time_completion", "cancelled"}
    timing = dict(version="1", run="11", receipt_sequence="7", sqlstate="00000",
                  planner_ns="17000", qualification_ns="15000",
                  transport_ns="20000" if provider_work else "na",
                  provider_ns="70000" if provider_work else "na",
                  materialise_ns="60000" if provider_work else "na",
                  delivery_ns="4500", first_row_ns="90000", run_ns="100000")
    receipt = dict(sequence="7", engine="duckdb" if reason == "selected" else "postgresql",
                   eligible="pass", safe="pass", beneficial="pass",
                   provider_scans="2" if reason == "selected" else "0",
                   reason=reason, delivery="materialized" if reason == "selected" else "native",
                   proposals="1", invocation="simple", protocol="text",
                   provider="pg_duckdb", plan="1234", profile="synthetic-window")
    if reason in {"capacity", "provider"}:
        receipt.update(eligible="unknown", safe="unknown", beneficial="not_evaluated", profile="none")
    if reason == "profile_unknown":
        receipt.update(beneficial="unknown", profile="none")
    if reason in {"slow_recent", "slow_requalification", "slow_state_full", "slow_clock_invalid"}:
        receipt.update(beneficial="veto")
    if reason == "cancelled":
        timing.update(receipt_sequence="0", sqlstate="57014", delivery_ns="na", first_row_ns="na")
        raw_receipt = "failed;stage=run;sqlstate=57014;reason=selected;provider=pg_duckdb"
    else:
        raw_receipt = ";".join(f"{key}={value}" for key, value in receipt.items())
    return {
        "schema_version": 1,
        "records": {
            "stage_timings": {"identity": dict(IDENTITY),
                              "value": ";".join(f"{key}={value}" for key, value in timing.items())},
            "qualified_evidence": {"version": 1, "identity": dict(IDENTITY), "value": raw_receipt},
            "decision_snapshot": {"value": COMPLETE},
        },
    }


def change_value(document, record, before, after):
    wrapper = document["records"][record]
    assert before in wrapper["value"]
    wrapper["value"] = wrapper["value"].replace(before, after, 1)


def event(trace, name):
    return next(item for item in trace["traceEvents"] if item["name"] == name)


class ExecutionTraceTest(unittest.TestCase):
    def assert_incomplete(self, document, issue):
        trace = build_trace(document)
        metadata = trace["otherData"]
        self.assertEqual(metadata["status"], "incomplete")
        self.assertIn(issue, metadata["issues"])
        self.assertNotIn("identity", metadata)
        self.assertNotIn("outcome", metadata)
        self.assertEqual(event(trace, "trace.incomplete")["ph"], "i")
        return trace

    def test_selected_receipt_and_shadow_are_distinct(self):
        trace = build_trace(capture())
        self.assertEqual(trace["otherData"]["status"], "complete")
        self.assertTrue(trace["otherData"]["diagnostic"])
        self.assertEqual(trace["otherData"]["identity"], IDENTITY)
        self.assertEqual(trace["otherData"]["outcome"], "selected")
        self.assertEqual(event(trace, "receipt.outcome")["args"]["engine"], "duckdb")
        self.assertEqual(event(trace, "receipt.reason")["args"]["code"], "selected")
        self.assertEqual(event(trace, "receipt.beneficial")["args"]["decision"], "pass")
        self.assertEqual(event(trace, "snapshot.select.beneficial")["args"]["decision"], "unknown")
        self.assertEqual(event(trace, "snapshot.legacy_p0.decision_reason")["args"]["code"], "400")
        self.assertEqual(event(trace, "snapshot.legacy_p0.reason")["args"]["code"], "ok")
        self.assertEqual(event(trace, "snapshot.select.preflight")["args"]["code"], "preflight_passed")
        self.assertEqual(event(trace, "snapshot.barrier")["args"]["decision"], "closed")
        self.assertEqual(event(trace, "snapshot.observation")["args"]["policy"], "pass_through")
        for gate in ("eligible", "safe", "beneficial"):
            for lane in ("receipt", "snapshot.legacy_p0", "snapshot.select"):
                decision = event(trace, f"{lane}.{gate}")
                self.assertEqual(decision["ph"], "i")
                self.assertEqual(decision["s"], "t")

    def test_stages_preserve_duration_and_unknown_placement(self):
        trace = build_trace(capture())
        self.assertEqual(trace["displayTimeUnit"], "ns")
        spans = [item for item in trace["traceEvents"] if item["ph"] == "X"]
        self.assertEqual({item["name"] for item in spans}, set(STAGES))
        self.assertEqual(len({item["tid"] for item in spans}), len(STAGES))
        self.assertEqual(len({item["pid"] for item in spans}), 1)
        self.assertEqual(event(trace, "provider_ns")["dur"], 70)
        self.assertEqual(event(trace, "provider_ns")["args"]["duration_ns"], "70000")
        for span in spans:
            self.assertEqual(span["ts"], 0)
            expected = "run_relative" if span["name"] in {"first_row_ns", "run_ns"} else "duration_only"
            self.assertEqual(span["args"]["placement"], expected)
        self.assertEqual(event(trace, "run_ns")["dur"], 100)
        self.assertEqual(event(trace, "first_row_ns")["dur"], 90)

    def test_native_refusals(self):
        for code in ("capacity", "provider", "profile_unknown"):
            with self.subTest(code=code):
                trace = build_trace(capture(code))
                self.assertEqual(trace["otherData"]["status"], "complete")
                self.assertEqual(trace["otherData"]["outcome"], "native_refusal")
                self.assertEqual(event(trace, "receipt.reason")["args"]["code"], code)
                self.assertEqual(event(trace, "receipt.outcome")["args"]["engine"], "postgresql")
                absent = event(trace, "provider_ns")
                self.assertEqual(absent["ph"], "i")
                self.assertFalse(absent["args"]["observed"])
                self.assertNotIn("dur", absent)

    def test_provider_not_observed_form_has_no_invented_gates(self):
        document = capture("provider")
        document["records"]["qualified_evidence"]["value"] = "not_observed;reason=provider;engine=postgresql"
        change_value(document, "stage_timings", "receipt_sequence=7", "receipt_sequence=0")
        trace = build_trace(document)
        self.assertEqual(trace["otherData"]["status"], "complete")
        self.assertEqual(trace["otherData"]["outcome"], "native_refusal")
        self.assertEqual(event(trace, "receipt.outcome")["args"]["state"], "not_observed")
        self.assertFalse(any(item["name"] == "receipt.eligible" for item in trace["traceEvents"]))

    def test_downstream_duckdb_observation_is_not_a_qualified_selection(self):
        document = capture("provider")
        document["records"]["qualified_evidence"]["value"] = "not_observed;reason=downstream;engine=duckdb"
        change_value(document, "stage_timings", "receipt_sequence=7", "receipt_sequence=0")
        for before, after in (("engine=unknown", "engine=duckdb"),
                              ("verification=unverified", "verification=verified"),
                              ("observation=no_authoritative_match",
                               "observation=duckdb_scan_at_downstream_boundary")):
            change_value(document, "decision_snapshot", before, after)
        trace = build_trace(document)
        self.assertEqual(trace["otherData"]["status"], "complete")
        self.assertEqual(trace["otherData"]["outcome"], "not_observed")
        self.assertEqual(event(trace, "snapshot.observation")["args"]["verification"], "verified")

    def test_fallback_keeps_provider_work(self):
        for reason in ("resource_completion", "source_data", "time_completion"):
            with self.subTest(reason=reason):
                trace = build_trace(capture(reason))
                self.assertEqual(trace["otherData"]["status"], "complete")
                self.assertEqual(trace["otherData"]["outcome"], "fallback")
                self.assertEqual(event(trace, "receipt.reason")["args"]["code"], reason)
                self.assertEqual(event(trace, "receipt.outcome")["args"]["engine"], "postgresql")
                self.assertEqual(event(trace, "provider_ns")["dur"], 70)

    def test_completion_feedback_refusals_do_not_claim_provider_work(self):
        for reason in ("slow_recent", "slow_requalification", "slow_state_full", "slow_clock_invalid"):
            with self.subTest(reason=reason):
                trace = build_trace(capture(reason))
                self.assertEqual(trace["otherData"]["status"], "complete")
                self.assertEqual(trace["otherData"]["outcome"], "native_refusal")
                self.assertEqual(event(trace, "receipt.reason")["args"]["code"], reason)
                self.assertFalse(event(trace, "provider_ns")["args"]["observed"])

    def test_completion_feedback_refusal_requires_prescan_veto(self):
        for before, after in (("provider_scans=0", "provider_scans=1"),
                              ("beneficial=veto", "beneficial=pass"),
                              ("plan=1234", "plan=0"),
                              ("profile=synthetic-window", "profile=none"),
                              ("proposals=1", "proposals=0")):
            with self.subTest(field=before):
                document = capture("slow_recent")
                change_value(document, "qualified_evidence", before, after)
                self.assert_incomplete(document, "qualified_evidence.invalid")

    def test_cancelled_execution_does_not_claim_selection(self):
        trace = build_trace(capture("cancelled"))
        self.assertEqual(trace["otherData"]["status"], "complete")
        self.assertEqual(trace["otherData"]["outcome"], "cancelled")
        self.assertEqual(event(trace, "receipt.outcome")["args"]["sqlstate"], "57014")
        self.assertEqual(event(trace, "receipt.reason")["args"]["code"], "selected")
        self.assertNotIn("engine", event(trace, "receipt.outcome")["args"])
        self.assertFalse(event(trace, "first_row_ns")["args"]["observed"])
        self.assertFalse(any(item["name"] == "receipt.safe" for item in trace["traceEvents"]))

    def test_missing_identity_is_never_reconstructed_from_sequence(self):
        for name in ("stage_timings", "qualified_evidence"):
            with self.subTest(record=name):
                document = capture()
                del document["records"][name]["identity"]
                trace = self.assert_incomplete(document, name + ".missing_identity")
                self.assertNotEqual(event(trace, "run_ns")["pid"], event(trace, "receipt.outcome")["pid"])
                self.assertFalse(event(trace, "receipt.outcome")["args"]["correlated"])

    def test_each_identity_component_must_match(self):
        for name, key, wrong in (
                (name, key, value)
                for name in ("stage_timings", "qualified_evidence")
                for key, value in (("cid", "f" * 32), ("g", "2"), ("e", "2"))):
            with self.subTest(record=name, key=key):
                document = capture()
                document["records"][name]["identity"][key] = wrong
                self.assert_incomplete(document, "identity_mismatch")
        document = capture()
        document["records"]["decision_snapshot"]["identity"] = dict(IDENTITY)
        change_value(document, "decision_snapshot", ";e=1;", ";e=2;")
        self.assert_incomplete(document, "decision_snapshot.identity_mismatch")
        document = capture()
        change_value(document, "decision_snapshot", ";e=1;", ";e=2;")
        self.assert_incomplete(document, "identity_mismatch")
        document = capture()
        largest = "18446744073709551615"
        for name in ("stage_timings", "qualified_evidence"):
            document["records"][name]["identity"].update(g=largest, e=largest)
        change_value(document, "decision_snapshot", ";g=1;e=1;", f";g={largest};e={largest};")
        trace = build_trace(document)
        self.assertEqual(trace["otherData"]["status"], "complete")
        self.assertEqual(trace["otherData"]["identity"]["e"], largest)

    def test_missing_and_non_evidence_records(self):
        for name in capture()["records"]:
            with self.subTest(record=name):
                document = capture()
                del document["records"][name]
                self.assert_incomplete(document, name + ".missing")
        for raw in ("v=3;sv=3;s=denied",
                    "v=3;sv=3;s=none;cid=" + IDENTITY["cid"] + ";g=1;e=0"):
            document = capture()
            document["records"]["decision_snapshot"]["value"] = raw
            self.assert_incomplete(document, "decision_snapshot.no_evidence")
        for raw in ("none", "pending", "denied"):
            document = capture()
            document["records"]["qualified_evidence"]["value"] = raw
            self.assert_incomplete(document, "qualified_evidence.no_evidence")

    def test_consistency_checks_do_not_supply_identity(self):
        document = capture()
        change_value(document, "stage_timings", "receipt_sequence=7", "receipt_sequence=8")
        self.assert_incomplete(document, "receipt_sequence_mismatch")
        document = capture("cancelled")
        change_value(document, "stage_timings", "sqlstate=57014", "sqlstate=00000")
        self.assert_incomplete(document, "sqlstate_mismatch")
        document = capture()
        change_value(document, "qualified_evidence", "safe=pass", "safe=unknown")
        self.assert_incomplete(document, "qualified_evidence.invalid")
        document = capture("resource_completion")
        change_value(document, "qualified_evidence", "proposals=1", "proposals=0")
        self.assert_incomplete(document, "qualified_evidence.invalid")

    def test_a_start_failure_or_explain_cannot_own_an_executor_run(self):
        document = capture("cancelled")
        change_value(document, "qualified_evidence", "stage=run", "stage=start")
        self.assert_incomplete(document, "no_executor_run")
        document = capture("provider")
        document["records"]["qualified_evidence"]["value"] = "not_observed;reason=explain;engine=postgresql"
        change_value(document, "stage_timings", "receipt_sequence=7", "receipt_sequence=0")
        self.assert_incomplete(document, "no_executor_run")

    def test_versions_and_malformed_inputs(self):
        for name, before, after in (
                ("stage_timings", "version=1", "version=2"),
                ("stage_timings", "run=11", "run=11;run=12"),
                ("stage_timings", "run_ns=100000", "run_ns=1"),
                ("stage_timings", "run_ns=100000", "run_ns=9223372036854775808"),
                ("stage_timings", "materialise_ns=60000", "materialise_ns=80000"),
                ("stage_timings", "planner_ns=17000", "planner_ns=0"),
                ("qualified_evidence", "provider_scans=2", "provider_scans=-1"),
                ("qualified_evidence", "sequence=7", "sequence=7;sequence=8"),
                ("qualified_evidence", "profile=synthetic-window", "profile=synthetic;extra"),
                ("decision_snapshot", "v=3", "v=2")):
            with self.subTest(record=name, field=before):
                document = capture()
                change_value(document, name, before, after)
                self.assert_incomplete(document, name + ".invalid")
        document = capture()
        document["records"]["qualified_evidence"]["version"] = True
        self.assert_incomplete(document, "qualified_evidence.invalid")
        for bad in ("0", "01", "18446744073709551616", 1, None):
            document = capture()
            document["records"]["stage_timings"]["identity"]["g"] = bad
            self.assert_incomplete(document, "stage_timings.invalid_identity")

    def test_raw_values_and_unknown_fields_are_never_exported(self):
        secret = "PRIVATE_PAYLOAD_SENTINEL"
        document = capture()
        change_value(document, "qualified_evidence", "profile=synthetic-window", "profile=" + secret)
        change_value(document, "qualified_evidence", "provider=pg_duckdb", "provider=" + secret)
        document["records"]["qualified_evidence"]["value"] += ";workload=1324354657687980"
        self.assertEqual(build_trace(document)["otherData"]["status"], "complete")
        self.assertNotIn(secret, json.dumps(build_trace(document)))
        self.assertNotIn("1324354657687980", json.dumps(build_trace(document)))
        document["records"]["stage_timings"]["sql"] = "SELECT " + secret
        trace = self.assert_incomplete(document, "stage_timings.invalid")
        self.assertNotIn(secret, json.dumps(trace))
        document = capture()
        change_value(document, "qualified_evidence", "reason=selected", "reason=" + secret)
        trace = self.assert_incomplete(document, "qualified_evidence.invalid")
        self.assertNotIn(secret, json.dumps(trace))

    def test_public_example_is_intentionally_synthetic(self):
        sample = ROOT / "tools/phase7/examples/execution-trace-synthetic.json"
        self.assertEqual(json.loads(sample.read_text()), capture())

    def test_command_line_writes_complete_and_incomplete_json(self):
        with tempfile.TemporaryDirectory() as path:
            directory = Path(path)
            source, output = directory / "capture.json", directory / "trace.json"
            valid = capture()
            partial = copy.deepcopy(valid)
            del partial["records"]["stage_timings"]["identity"]
            for index, (encoded, exit_code, status) in enumerate((
                    (json.dumps(valid), 0, "complete"),
                    (json.dumps(partial), 1, "incomplete"),
                    ('{"schema_version":1,"schema_version":1,"records":{}}', 1, "incomplete"),
                    ("{PRIVATE_PAYLOAD_SENTINEL", 1, "incomplete"),
                    (" " * 16385, 1, "incomplete"))):
                with self.subTest(status=status, index=index):
                    source.write_text(encoded)
                    target = output.with_name(f"trace-{index}.json")
                    run = subprocess.run(
                        [sys.executable, "-m", "tools.phase7.execution_trace",
                         str(source), str(target)], cwd=ROOT, capture_output=True, text=True)
                    self.assertEqual(run.returncode, exit_code, run.stderr)
                    self.assertEqual(json.loads(target.read_text())["otherData"]["status"], status)
                    self.assertNotIn("PRIVATE_PAYLOAD_SENTINEL", target.read_text() + run.stderr)
            source.write_text(json.dumps(valid))
            original = source.read_bytes()
            command = [sys.executable, "-m", "tools.phase7.execution_trace", str(source)]
            run = subprocess.run(command + [str(source)], cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(run.returncode, 2)
            self.assertEqual(source.read_bytes(), original)
            run = subprocess.run(command + ["-"], cwd=ROOT, capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(run.stdout)["otherData"]["status"], "complete")


# Synthetic v2 parser vectors; actual execution examples are generated by the
# qualified diagnostics integration test from real PostgreSQL wire results.
def actual_fields():
    fields = dict.fromkeys(EXECUTION_FIELDS, "na")
    fields.update(version="2", source="executor_run", state="decision", cid=IDENTITY["cid"], g="2", run="9",
                  sqlstate="00000", receipt_sequence="7", engine="duckdb", reason="selected", delivery="materialized",
                  eligible="pass", safe="pass", beneficial="pass", provider_scans="1", proposals="1",
                  invocation="custom_bind", protocol="text", native_plan="redacted", provider_plan="redacted",
                  query_id="18446744073709551615", receipt_plan="18446744073709551615",
                  plan_fingerprint="18446744073709551615", native_structure="123456789123456789",
                  provider_structure="22222222222222", runtime_identity="33333333333333", calibration_stack_id="44444444444444",
                  profile_id="55555555555555", valid_from_us="1", expires_at_us="200", cache_ppm="999999",
                  concurrency="1", workers="1", monitor="0", stats_confident="on", limits_verified="on",
                  wall_start_us="1234567890", clock="monotonic", planner_ns="0", decision_ns="50", route_end_ns="52",
                  executor_start_ns="54", executor_end_ns="80", restore_start_ns="82", first_row_ns="70", run_ns="100",
                  adopt_calls="1", adopt_start_ns="10", adopt_end_ns="45", adopt_total_ns="35",
                  cleanup_calls="1", cleanup_start_ns="83", cleanup_end_ns="95", cleanup_total_ns="12",
                  native_rerun="no", provider_ns="36", transport_ns="12", materialise_ns="20", delivery_ns="4")
    return fields


def actual_capture(fields=None, **extra):
    fields = actual_fields() if fields is None else fields
    return dict(schema_version=2, previous_identity=None,
                execution_evidence=";".join(f"{key}={value}" for key, value in fields.items()), **extra)


class ActualExecutionTraceTest(unittest.TestCase):
    def test_selected_identity_full_range_and_nonoverlapping_residual(self):
        fields = actual_fields()
        _, observed, timings, _ = read_execution(actual_capture(fields)["execution_evidence"])
        self.assertEqual(observed["receipt_plan"], "18446744073709551615")
        self.assertEqual(timings["planner_ns"], 0)
        trace = build_trace(actual_capture(fields))
        self.assertEqual(trace["otherData"]["status"], "complete")
        self.assertEqual(trace["otherData"]["identity"], {key: fields[key] for key in EXECUTION_KEY})
        spans = {event["name"]: event for event in trace["traceEvents"] if event["ph"] == "X"}
        self.assertEqual(spans["gap between measured phases"]["args"]["duration_ns"], "4")
        self.assertEqual(spans["planner_ns"]["args"]["duration_ns"], "0")
        self.assertTrue(spans["provider_ns"]["args"]["overlap"])
        encoded = json.dumps(trace)
        for name in ("query_id", "receipt_plan", "native_structure", "provider_structure", "runtime_identity",
                     "calibration_stack_id", "profile_id"):
            self.assertNotIn(fields[name], encoded)

    def test_fallback_and_client_have_independent_origins(self):
        fields = actual_fields()
        fields.update(engine="postgresql", reason="time_completion", delivery="native", fallback_reason="time_completion",
                      native_rerun="completed", failed_attempt_ns="35")
        client = {"identity": {name: fields[name] for name in EXECUTION_KEY}, "scheduled_ns": "10000000",
                  "send_ns": "10000100", "completion_ns": "2000", "first_row_ns": "1200"}
        trace = build_trace(actual_capture(fields, benchmark=client))
        self.assertEqual(trace["otherData"]["outcome"], "fallback")
        spans = {event["name"]: event for event in trace["traceEvents"] if event["ph"] == "X"}
        self.assertEqual(spans["native rerun"]["args"]["duration_ns"], "26")
        self.assertEqual(spans["send to ReadyForQuery"]["pid"], 2)
        self.assertEqual(spans["send to ReadyForQuery"]["ts"], .1)
        self.assertEqual(spans["ExecutorRun"]["pid"], 1)
        self.assertEqual(spans["ExecutorRun"]["ts"], 0)

    def test_missing_stale_and_continuation(self):
        document = actual_capture()
        fields = actual_fields()
        document["previous_identity"] = {key: fields[key] for key in EXECUTION_KEY}
        self.assertIn("execution.stale_or_gap", build_trace(document)["otherData"]["issues"])
        document["previous_identity"]["run"] = "8"
        self.assertEqual(build_trace(document)["otherData"]["status"], "complete")
        fields.update(state="continuation", receipt_sequence="0", engine="na", reason="na", delivery="na",
                      eligible="na", safe="na", beneficial="na", provider_scans="na", receipt_plan="na",
                      invocation="na", protocol="na")
        trace = build_trace(actual_capture(fields))
        self.assertIn("execution.continuation", trace["otherData"]["issues"])
        document["execution_evidence"] = "none"
        self.assertIn("execution.no_evidence", build_trace(document)["otherData"]["issues"])

    def test_failure_does_not_invent_actual_engine(self):
        fields = actual_fields()
        fields.update(state="failed", sqlstate="57014", receipt_sequence="0", engine="na", reason="native_executor",
                      delivery="na", eligible="na", safe="na", beneficial="na", provider_scans="na", receipt_plan="na",
                      invocation="na", protocol="na", first_row_ns="na")
        trace = build_trace(actual_capture(fields))
        self.assertIn("execution.failed", trace["otherData"]["issues"])
        self.assertIn('"outcome": "cancelled"', json.dumps(trace))

    def test_rejects_malformed_and_contradictory_evidence(self):
        for update in ({"decision_ns": "90"}, {"cleanup_end_ns": "20"}, {"native_rerun": "completed"},
                       {"clock": "unavailable"}, {"provider_scans": "-1"}, {"profile_id": "PRIVATE_PAYLOAD_SENTINEL"},
                       {"receipt_plan": "2"}, {"wall_start_us": "9223372036854775808"},
                       {"materialise_ns": "200"}, {"provider_ns": "200"}, {"adopt_total_ns": "36"},
                       {"adopt_end_ns": "60", "adopt_total_ns": "50"},
                       {"adopt_calls": "0", "adopt_start_ns": "na", "adopt_end_ns": "na", "adopt_total_ns": "na"},
                       {"engine": "postgresql", "reason": "slow_recent", "delivery": "native", "beneficial": "pass"}):
            with self.subTest(update=update):
                fields = dict(actual_fields(), **update)
                trace = build_trace(actual_capture(fields))
                self.assertIn("execution.invalid", trace["otherData"]["issues"])
                self.assertNotIn("PRIVATE_PAYLOAD_SENTINEL", json.dumps(trace))
        for phase in ("adopt", "cleanup"):
            fields = actual_fields()
            fields[phase + "_end_ns"] = fields[phase + "_total_ns"] = "na"
            self.assertIn("execution." + phase + "_timing_unavailable", build_trace(actual_capture(fields))["otherData"]["issues"])
        fields = dict(actual_fields(), engine="postgresql", reason="slow_recent", delivery="native", beneficial="veto",
                      provider_scans="0", provider_ns="na", materialise_ns="na", transport_ns="na")
        self.assertEqual(build_trace(actual_capture(fields))["otherData"]["status"], "complete")
        fields["profile_id"] = "na"
        self.assertIn("execution.calibration_or_plan_unavailable", build_trace(actual_capture(fields))["otherData"]["issues"])
        document = actual_capture()
        document["execution_evidence"] += ";run=10"
        self.assertIn("execution.invalid", build_trace(document)["otherData"]["issues"])


    def test_fixture_replay_requires_actual_qualified_receipt(self):
        from tests.phase7.select_carrier.qualified_diagnostics import verify_pair, verify_sample
        # A missing record with normal rows is valid for a routing-off control
        # but cannot certify a qualified fixture's expected selected lane.
        fields = actual_fields()
        fields.update(state="missing", receipt_sequence="0", engine="na", reason="na", delivery="na",
                      eligible="na", safe="na", beneficial="na", provider_scans="na", receipt_plan="na",
                      invocation="na", protocol="na")
        row = dict(scenario="literal", pair=0, client=dict(scheduled_ns=0, send_ns=1, first_row_ns=2, completion_ns=1000),
                   result=dict(sqlstate="00000", transaction="I", rows=1, protocol_sha256="0" * 64),
                   raw_receipt=None, receipt={}, record_fetch_ns=100, plain_show_ns=100, fetch_order="record_first")
        off = dict(row, enabled=False, raw="none")
        on = dict(row, enabled=True, raw=actual_capture(fields)["execution_evidence"])
        with self.assertRaises(ValueError):
            verify_pair(off, on)
        with self.assertRaises(ValueError):
            verify_sample(dict(row, enabled=False, pair=True), False)
        with self.assertRaises(ValueError):
            verify_sample(dict(row, enabled=False, client=dict(row["client"], first_row_ns=None)), False)
        for update in ({"rows": -1}, {"transaction": "invalid"}, {"protocol_sha256": "invalid"}, {"rows": True}):
            with self.subTest(update=update), self.assertRaises(ValueError):
                verify_sample(dict(row, enabled=False, result=dict(row["result"], **update)), False)


if __name__ == "__main__":
    unittest.main()
