#!/usr/bin/env python3
"""Generated parity and witnessed execution of the fitted grouped SELECT family."""

import argparse
import hashlib
import json
import math
import random
import re
import struct
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path

from tests.phase7.select_carrier.grouped_subject import grouped_select
from tests.phase7.select_carrier.protocol import connect, data_rows, message, one_value, query
from tests.phase7.select_carrier.qualified_timings import configure
from tools.phase7.generated_differential import FIXED_SEEDS
from tools.phase7.qib06 import contract, report, run
from tools.phase7.qualified_differential import error_fields, require, sample, verify_context
from tools.phase7.select_site.measurement_plan import GROUPED_COHORTS, expected_grouped_descriptor, grouped_cohort


SCHEMA = "pg_qi.qualified_grouped_differential.v1"
OPERATION = "grouped_smallint_count_sum_with_range"
UNCALIBRATED = "not_observed;reason=uncalibrated;engine=postgresql"


@dataclass(frozen=True)
class Case:
    name: str
    form: str
    threshold: int
    seed: int | None
    cohort: str | None
    expected: str = "selected"
    reason: str = "selected"
    plan: str = "force_custom_plan"
    output_format: int = 0
    read_only: bool = True
    sqlstate: str = "00000"
    unsupported_filter: bool = False

    def statement(self):
        value = f"BIGINT '{self.threshold}'" if self.form == "literal" else "$1"
        if self.unsupported_filter:
            value += " AND id::oid <> 25"
        return grouped_select(value)

    def inputs(self):
        if self.form == "literal":
            return []
        if self.sqlstate != "00000":
            return [(20, 0, b"invalid-bigint")]
        return [(20, 1, struct.pack("!q", self.threshold))]

    def spec(self):
        return {**asdict(self), "operation": OPERATION, "sql": self.statement(),
                "inputs": [{"oid": oid, "format": fmt, "value_hex": value.hex()}
                           for oid, fmt, value in self.inputs()]}


def cases():
    result = []
    # Distinct inputs in each prospectively declared cohort, away from
    # endpoints and disjoint from all fitting, validation and confirmation.
    for cohort, phases in GROUPED_COHORTS.items():
        used = {value for values in phases.values() for value in values}
        bounds = (min(phases["training"]) + 10000, max(phases["training"]) - 10000)
        for seed in FIXED_SEEDS:
            rng = random.Random(seed)
            threshold = rng.randrange(*bounds)
            while threshold in used:
                threshold = rng.randrange(*bounds)
            used.add(threshold)
            result.extend(Case(f"{cohort}-{form}-{seed}", form, threshold, seed, cohort)
                          for form in ("literal", "bind"))
    first = result[0]
    value, seed, cohort = first.threshold, first.seed, first.cohort
    result.extend((
        Case("generic-bind", "bind", value, seed, cohort, "refused", "generic", plan="force_generic_plan"),
        Case("binary-bind", "bind", value, seed, cohort, "refused", "site_scope", output_format=1),
        Case("read-write-literal", "literal", value, seed, cohort, "refused", "site_scope", read_only=False),
        Case("uncalibrated-region", "literal", 580001, None, None, "refused", "uncalibrated"),
        Case("unsupported-predicate", "literal", value, seed, cohort, "refused", "unsupported", unsupported_filter=True),
        Case("invalid-integer-bind", "bind", value, seed, cohort, "input-error", "bind", sqlstate="22P02"),
    ))
    return result


def observation(replies):
    errors = [error_fields(payload)[b"C"].decode() for kind, payload in replies if kind == b"E"]
    descriptions = [[list(column) for column in run.describe(payload)] for kind, payload in replies if kind == b"T"]
    notices = [error_fields(payload).get(b"M", b"").decode() for kind, payload in replies if kind == b"N"]
    require(len(errors) <= 1 and len(descriptions) <= 1 and replies[-1][0] == b"Z", "unexpected grouped result framing")
    rows = [payload for kind, payload in replies if kind == b"D"]
    digest = hashlib.sha256()
    width = len(expected_grouped_descriptor())
    for row in rows:
        require(struct.unpack_from("!H", row)[0] == width, "unexpected grouped row width")
        # Check the protocol fields and preserve every ordered value, including
        # NULLs and binary negative-control results, in a compact digest.
        data_rows([(b"D", row)])
        digest.update(message(b"D", row))
    return {"result": {"sqlstate": errors[0] if errors else "00000", "transaction": replies[-1][1].decode(),
                       "types": descriptions[0] if descriptions else None, "row_count": len(rows),
                       "rows_sha256": digest.hexdigest(),
                       "commands": [payload.rstrip(b"\0").decode() for kind, payload in replies if kind == b"C"]},
            "scan_notices": [notice for notice in notices if notice.startswith("(PGDuckDB/PostgresTableReader)")]}


def native_plan(socket, case):
    with connect(socket, timeout=120) as wire:
        configure(wire, "off", False)
        return json.loads(one_value(wire, "EXPLAIN (FORMAT JSON) " + case.statement()))[0]["Plan"]


def outside_native_windows(plan, calibration):
    """Use conservative bounds for EXPLAIN's rounded cost/row estimates."""
    require(plan["Node Type"] != "Custom Scan", "expected the PostgreSQL native plan")
    dimensions = (("native_startup_cost", "Startup Cost", 1000, 6),
                  ("native_total_cost", "Total Cost", 1000, 6), ("native_rows", "Plan Rows", 1, 1))
    observed = []
    for axis, key, scale, padding in dimensions:
        value = plan[key]
        require(type(value) in (int, float) and math.isfinite(value) and value >= 0, "invalid native estimate")
        estimate = math.ceil(value * scale)
        observed.append((calibration["axes"].index(axis), estimate - padding, estimate + padding))
    return all(any(high < window["lower"][axis] or low > window["upper"][axis]
                   for axis, low, high in observed) for window in calibration["windows"].values())


def verify_lane(case, lane, mode, calibration, plan=None):
    verify_context(case, lane, mode, calibration)
    result = lane["result"]
    require(result["sqlstate"] == case.sqlstate and result["transaction"] == "I", f"{case.name}/{mode}: SQLSTATE or transaction")
    if case.sqlstate == "00000":
        columns = [[name, oid, typmod, case.output_format] for name, oid, typmod, _ in expected_grouped_descriptor()]
        count = result["row_count"]
        require(result["types"] == columns and type(count) is int and 1 <= count <= 65537 and
                re.fullmatch(r"[0-9a-f]{64}", result["rows_sha256"]) and result["commands"] == [f"SELECT {count}"] and
                lane["recovery"] is None, f"{case.name}/{mode}: grouped result shape or completion")
    else:
        require(result["types"] is None and result["row_count"] == 0 and
                result["rows_sha256"] == hashlib.sha256(b"").hexdigest() and result["commands"] == [] and
                lane["recovery"] == "1", f"{case.name}/{mode}: integer Bind failure or recovery")
    if mode == "off" or case.expected == "input-error":
        require(lane["receipt_before"] == lane["receipt"] == "none" and lane["scan_notices"] == [],
                f"{case.name}/{mode}: unexpected or stale execution receipt")
        return 0
    raw = lane["receipt"]
    receipt = report.receipt_fields(raw)
    require(lane["receipt_before"] == "none" and raw != "none", f"{case.name}: stale receipt")
    if case.expected == "selected":
        require(case.cohort == grouped_cohort(case.threshold), f"{case.name}: wrong frozen cohort")
        selected, invalid = report.check_receipt("qualified", 1, {"kind": "analytic_" + case.form,
                                                  "analytic_input": case.threshold, **result,
                                                  "command_tag": result["commands"][0]}, receipt, calibration)
        require(selected and not invalid and receipt["provider_scans"] == "1" and
                receipt.get("invocation") == ("simple" if case.form == "literal" else "custom_bind") and
                receipt.get("protocol") == "text" and receipt.get("delivery") == "materialized" and
                receipt.get("sequence") == "1" and calibration["windows"][receipt["profile"]]["instance"] == "fresh",
                f"{case.name}: missing fitted grouped delegation: {raw}")
        scans = lane["scan_notices"]
        require(len(scans) == 1 and "FROM public.grouped_heap" in scans[0] and "EXECUTING:" in scans[0] and
                "Seq Scan on grouped_heap" in scans[0], f"{case.name}: missing actual grouped scan")
        filters = [line.strip() for line in scans[0].splitlines() if line.strip().startswith("Filter:")]
        require(len(filters) == 1 and re.fullmatch(rf"Filter: \(id >= (?:{case.threshold}|'{case.threshold}'::bigint)\)", filters[0]),
                f"{case.name}: provider scanned a different range")
        return 1
    if case.reason in ("generic", "uncalibrated") or (case.reason == "unsupported" and raw == UNCALIBRATED):
        require(raw == UNCALIBRATED, f"{case.name}: expected an uncalibrated native plan: {raw}")
        if case.reason != "generic":
            require(plan is not None and outside_native_windows(plan, calibration),
                    f"{case.name}: missing native estimates outside every fitted window")
    else:
        reasons = {"site_scope"} if case.reason == "site_scope" else {
            "site_scope", "provider", "semantics", "plan", "profile_unknown"}
        require(receipt.get("engine") == "postgresql" and receipt.get("reason") in reasons and
                receipt.get("sequence") == "1" and receipt.get("provider_scans") == "0", f"{case.name}: unexpected refusal: {raw}")
        if receipt.get("reason") == "site_scope":
            require(receipt.get("proposals") == "0", f"{case.name}: site refusal after a proposal")
    require(lane["scan_notices"] == [], f"{case.name}: provider scanned despite refusal")
    return 0


def verify(document, calibration, calibration_sha256, revision):
    expected = cases()
    require(calibration.get("family") == "grouped" and document["schema"] == SCHEMA and document["revision"] == revision and
            document["calibration_sha256"] == calibration_sha256 and document["data_seal"] == calibration["data_seal_sha256"],
            "wrong grouped differential evidence identity")
    require(document["corpus"] == [case.spec() for case in expected] and
            [row["case"] for row in document["cases"]] == [case.name for case in expected], "different or incomplete grouped corpus")
    accepted, refused, errors = Counter(), Counter(), Counter()
    coverage = []
    for case, record in zip(expected, document["cases"], strict=True):
        native, qualified = record["native"], record["qualified"]
        verify_lane(case, native, "off", calibration)
        count = verify_lane(case, qualified, "qualified", calibration, record.get("native_plan"))
        require(native["result"] == qualified["result"], f"{case.name}: different ordered PostgreSQL result")
        receipt = report.receipt_fields(qualified["receipt"])
        coverage.append({"case": case.name, "cohort": case.cohort, "form": case.form, "operation": OPERATION,
                         "engine": receipt.get("engine", "none"), "provider_scans": count,
                         "reason": receipt.get("reason", "bind_error"), "sqlstate": qualified["result"]["sqlstate"]})
        if count:
            accepted[f"{case.cohort}/{case.form}"] += 1
        elif case.expected == "refused":
            refused[receipt.get("reason", "uncalibrated")] += 1
        else:
            errors[case.sqlstate] += 1
    require(set(accepted) == {f"{cohort}/{form}" for cohort in GROUPED_COHORTS for form in ("literal", "bind")},
            "missing accepted coverage of a grouped cohort or form")
    scans = sum(accepted.values())
    return {"operation": OPERATION, "cases": len(expected), "accepted_by_cohort_and_form": dict(accepted),
            "accepted": scans, "provider_scans": scans, "refusals_by_reason": dict(refused),
            "input_errors_by_sqlstate": dict(errors), "native_reference_cases": len(expected),
            "seeds": list(FIXED_SEEDS), "by_case": coverage}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("site", type=Path)
    parser.add_argument("data", type=Path)
    parser.add_argument("revision")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    require(re.fullmatch(r"[0-9a-f]{40}", args.revision), "expected exact source revision")
    calibration_file = args.site / "calibration.json"
    calibration = json.loads(calibration_file.read_text())
    calibration_sha256 = contract.file_sha256(calibration_file)
    corpus = cases()
    document = {"schema": SCHEMA, "revision": args.revision, "data_seal": calibration["data_seal_sha256"],
                "calibration_sha256": calibration_sha256, "corpus": [case.spec() for case in corpus], "cases": []}
    contract.write_json(args.output / "corpus.json", document["corpus"])
    socket = args.site / "socket"
    with connect(socket) as wire:
        files = [args.data / name.decode() for (name,) in data_rows(query(wire, (args.site / "cache-files.sql").read_text()))]
    with (args.output / "cases.jsonl").open("x") as stream:
        for case in corpus:
            record = {"case": case.name, "native": sample(socket, case, "off", files, observation),
                      "qualified": sample(socket, case, "qualified", files, observation)}
            if case.reason in ("uncalibrated", "unsupported"):
                record["native_plan"] = native_plan(socket, case)
            document["cases"].append(record)
            stream.write(json.dumps(record, sort_keys=True) + "\n")
            stream.flush()
    try:
        document["coverage"] = verify(document, calibration, calibration_sha256, args.revision)
    except (ValueError, KeyError) as error:
        document.update(status="FAIL", error=str(error))
    else:
        document["status"] = "PASS"
    contract.write_json(args.output / "report.json", document)
    print(json.dumps({key: document[key] for key in ("status", "coverage", "error") if key in document}), flush=True)
    return 0 if document["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
