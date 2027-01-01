#!/usr/bin/env python3
"""Generated parity and actual accepted delegation on the fitted reference site."""

import argparse
import json
import os
import random
import re
import struct
import sys
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path

from tests.phase7.select_carrier.measured_stats_confidence import wait_single
from tests.phase7.select_carrier.protocol import connect, data_rows, one_value, query, send, sql, typed_read
from tests.phase7.select_carrier.qualified_timings import configure
from tools.phase7.generated_differential import FIXED_SEEDS
from tools.phase7.qib06 import contract, report, run
from tools.phase7.select_site.measurement_plan import (calibration_configuration, calibration_work_mem,
                                                      observe_configuration)


SCHEMA = "pg_qi.qualified_differential.v1"
OPERATION = "seven_count_distinct_with_range_and_numeric"


@dataclass(frozen=True)
class Case:
    name: str
    form: str
    threshold: int
    seed: int | None
    expected: str = "selected"
    reason: str = "selected"
    plan: str = "force_custom_plan"
    output_format: int = 0
    read_only: bool = True
    sqlstate: str = "00000"
    amount: str = run.AMOUNT

    def statement(self):
        if self.form == "literal":
            return run.ANALYTIC.format(amount=self.amount + "::numeric") + str(self.threshold)
        return run.QUERIES["analytic_bind"][0]

    def inputs(self):
        if self.form == "literal":
            return []
        value = self.amount if self.sqlstate == "00000" else "invalid-numeric"
        return [(20, 1, struct.pack("!q", self.threshold)), (1700, 0, value.encode())]

    def spec(self):
        return {**asdict(self), "operation": OPERATION, "sql": self.statement(),
                "inputs": [{"oid": oid, "format": fmt, "value_hex": value.hex()}
                           for oid, fmt, value in self.inputs()]}


def cases():
    # PQ-94's fixed seeds generate inputs inside the calibrated range, distinct
    # from training, validation and confirmation thresholds.  Freeze all cases
    # independent of the fit and keep refusals in the same report.
    inputs = []
    for index, seed in enumerate(FIXED_SEEDS):
        rng = random.Random(seed)
        threshold = rng.randrange(300001, 760001)
        # Preserve the calibrated scale, magnitude and numeric payload size.
        # The aggregation over this data saturates in the fitted range, so
        # vary the numeric projection as well as proving the exact scan filter.
        amount = run.AMOUNT if index == 0 else "0." + "".join(str(rng.randint(1, 9)) for _ in range(38))
        inputs.append((seed, threshold, amount))
    result = [Case(f"{form}-{seed}", form, threshold, seed, amount=amount)
              for seed, threshold, amount in inputs for form in ("literal", "bind")]
    seed, threshold, _ = inputs[0]
    result.extend((
        Case("generic-bind", "bind", threshold, seed, "refused", "uncalibrated",
             plan="force_generic_plan"),
        Case("binary-bind", "bind", threshold, seed, "refused", "site_scope", output_format=1),
        Case("read-write-literal", "literal", threshold, seed, "refused", "site_scope", read_only=False),
        Case("invalid-numeric-bind", "bind", threshold, seed, "input-error", "bind",
             sqlstate="22P02"),
    ))
    return result


def require(condition, message):
    if not condition:
        raise ValueError(message)


def error_fields(payload):
    return {field[:1]: field[1:] for field in payload.split(b"\0") if field}


def observation(replies):
    errors = [error_fields(payload)[b"C"].decode() for kind, payload in replies if kind == b"E"]
    descriptions = [[list(column) for column in run.describe(payload)]
                    for kind, payload in replies if kind == b"T"]
    notices = [error_fields(payload).get(b"M", b"").decode() for kind, payload in replies if kind == b"N"]
    require(len(errors) <= 1 and len(descriptions) <= 1 and replies[-1][0] == b"Z",
            "unexpected result framing in one statement")
    rows = [[value.hex() if value is not None else None for value in row] for row in data_rows(replies)]
    return {"result": {"sqlstate": errors[0] if errors else "00000", "transaction": replies[-1][1].decode(),
                       "types": descriptions[0] if descriptions else None, "rows": rows, "row_count": len(rows),
                       "commands": [payload.rstrip(b"\0").decode() for kind, payload in replies if kind == b"C"]},
            "scan_notices": [notice for notice in notices if notice.startswith("(PGDuckDB/PostgresTableReader)")]}


def sample(socket, case, mode, files, calibration):
    run.prepare_cache(files, "warm")
    with connect(socket, timeout=120) as wire:
        # Observe setup with routing off; no SQL between the subject and its
        # receipt.  Each lane starts a new backend on the guarded immutable heap.
        work_mem_kb = calibration_work_mem(calibration)
        configuration = calibration_configuration(calibration)
        configure(wire, "off", False, work_mem_kb)
        query(wire, "SET duckdb.log_pg_explain=on")
        query(wire, "SET client_min_messages=notice")
        query(wire, f"SET plan_cache_mode={case.plan}")
        query(wire, f"SET default_transaction_read_only={'on' if case.read_only else 'off'}")
        wait_single(wire)
        pid = int(one_value(wire, "SELECT pg_backend_pid()"))
        observed_configuration = observe_configuration(wire, work_mem_kb, configuration)
        query(wire, f"SET pg_qi.routing_mode={mode}")
        settings = {name: one_value(wire, f"SHOW {name}").decode() for name in (
            "pg_qi.enabled", "pg_qi.routing_mode", "duckdb.force_execution", "duckdb.log_pg_explain",
            "pg_qi.qualified_evidence_version", "qi_select_test.data_seal", "qi_select_test.connections",
            "plan_cache_mode", "default_transaction_read_only")}
        capacity_before = one_value(wire, "SHOW qi_select_test.capacity").decode()
        before = one_value(wire, "SHOW pg_qi.qualified_evidence").decode()
        if case.form == "literal":
            replies = send(wire, sql(case.statement()))
        else:
            replies = typed_read(wire, case.statement().encode(), case.inputs(), case.output_format)
        after = one_value(wire, "SHOW pg_qi.qualified_evidence").decode()
        capacity_after = one_value(wire, "SHOW qi_select_test.capacity").decode()
        recovered = one_value(wire, "SELECT 1").decode() if case.sqlstate != "00000" else None
        observe_configuration(wire, work_mem_kb, observed_configuration)
        return {"settings": settings, "postgres_configuration": observed_configuration,
                "backend_pid": pid, "cpu_affinity": sorted(os.sched_getaffinity(pid)),
                "capacity_before": capacity_before, "capacity_after": capacity_after, "receipt_before": before,
                "receipt": after, "recovery": recovered, **observation(replies)}


def verify_lane(case, lane, mode, calibration):
    settings = {"pg_qi.enabled": "on", "pg_qi.routing_mode": mode, "duckdb.force_execution": "off",
                "duckdb.log_pg_explain": "on", "pg_qi.qualified_evidence_version": "1",
                "qi_select_test.data_seal": calibration["data_seal_sha256"], "qi_select_test.connections": "1",
                "plan_cache_mode": case.plan, "default_transaction_read_only": "on" if case.read_only else "off"}
    require(lane["settings"] == settings and lane["cpu_affinity"] == calibration["cpu_affinity"],
            f"{case.name}/{mode}: live site or session settings differ")
    configuration = calibration_configuration(calibration)
    if configuration is not None:
        require(lane.get("postgres_configuration") == configuration,
                f"{case.name}/{mode}: memory/I/O settings differ from calibration")
    require(type(lane["backend_pid"]) is int and lane["backend_pid"] > 0 and
            lane["capacity_before"] == lane["capacity_after"] == "free", f"{case.name}/{mode}: backend or capacity")
    result = lane["result"]
    require(result["sqlstate"] == case.sqlstate and result["transaction"] == "I", f"{case.name}/{mode}: SQLSTATE or transaction")
    if case.sqlstate == "00000":
        columns = [["count", 20, -1, case.output_format]] * 7 + [["amount", 1700, -1, case.output_format]]
        require(result["types"] == columns and result["row_count"] == len(result["rows"]) == 1 and
                len(result["rows"][0]) == len(columns) and
                all(isinstance(value, str) and re.fullmatch(r"(?:[0-9a-f]{2})+", value) for value in result["rows"][0])
                and result["commands"] == ["SELECT 1"], f"{case.name}/{mode}: result shape or completion")
        require(case.output_format != 0 or result["rows"][0][-1] == case.amount.encode().hex(),
                f"{case.name}/{mode}: incorrect input numeric projection")
        require(lane["recovery"] is None, f"{case.name}/{mode}: unexpected recovery observation")
    else:
        require(result["types"] is None and result["row_count"] == 0 and result["rows"] == result["commands"] == []
                and lane["recovery"] == "1", f"{case.name}/{mode}: Bind failure or recovery")
    if mode == "off" or case.expected == "input-error":
        require(lane["receipt_before"] == lane["receipt"] == "none" and lane["scan_notices"] == [],
                f"{case.name}/{mode}: unexpected execution or stale receipt")
        return 0

    raw = lane["receipt"]
    receipt = report.receipt_fields(raw)
    require(lane["receipt_before"] == "none" and raw != "none", f"{case.name}: stale receipt")
    if case.expected == "selected":
        selected, invalid = report.check_receipt("qualified", 1, {"kind": "analytic_" + case.form}, receipt, calibration)
        require(selected and not invalid and receipt["provider_scans"] == "1" and
                receipt.get("invocation") == ("simple" if case.form == "literal" else "custom_bind") and
                receipt.get("protocol") == "text" and receipt.get("delivery") == "materialized" and
                receipt.get("sequence") == "1" and
                calibration["windows"][receipt["profile"]]["instance"] == "fresh",
                f"{case.name}: missing accepted fitted delegation: {raw}")
        scans = lane["scan_notices"]
        require(len(scans) == 1 and scans[0].startswith("(PGDuckDB/PostgresTableReader)") and
                "FROM public.comparison_heap" in scans[0] and "EXECUTING:" in scans[0] and
                "Seq Scan on comparison_heap" in scans[0], f"{case.name}: missing actual provider scan")
        predicate = str(case.threshold) if case.form == "literal" else f"'{case.threshold}'::bigint"
        filters = [line.strip() for line in scans[0].splitlines() if line.strip().startswith("Filter:")]
        require(filters == [f"Filter: (id >= {predicate})"], f"{case.name}: provider scanned a different range")
        return 1

    # An uncalibrated generic plan is represented by the V1 not_observed
    # state, with no proposal or scan.  Other refusals need an explicit count.
    if case.reason == "uncalibrated":
        require(raw == "not_observed;reason=uncalibrated;engine=postgresql", f"{case.name}: {raw}")
    else:
        require(receipt.get("engine") == "postgresql" and receipt.get("reason") == case.reason and
                receipt.get("sequence") == "1" and receipt.get("provider_scans") == "0", f"{case.name}: unexpected refusal: {raw}")
    require(lane["scan_notices"] == [], f"{case.name}: provider scanned despite refusal")
    return 0


def verify(document, calibration, calibration_sha256, revision):
    expected = cases()
    require(document["schema"] == SCHEMA and document["revision"] == revision and
            document["calibration_sha256"] == calibration_sha256 and
            document["data_seal"] == calibration["data_seal_sha256"], "wrong differential evidence identity")
    require(document["corpus"] == [case.spec() for case in expected], "different or incomplete generated corpus")
    require([record["case"] for record in document["cases"]] == [case.name for case in expected],
            "missing, duplicate or reordered generated cases")
    accepted = Counter()
    refused = Counter()
    errors = Counter()
    scans = 0
    by_case = []
    for case, record in zip(expected, document["cases"], strict=True):
        native, qualified = record["native"], record["qualified"]
        verify_lane(case, native, "off", calibration)
        count = verify_lane(case, qualified, "qualified", calibration)
        require(native["result"] == qualified["result"], f"{case.name}: PostgreSQL result differs")
        scans += count
        receipt = report.receipt_fields(qualified["receipt"])
        by_case.append({"case": case.name, "form": case.form, "operation": OPERATION,
                        "engine": receipt.get("engine", "none"), "provider_scans": count,
                        "reason": receipt.get("reason", "bind_error"), "sqlstate": qualified["result"]["sqlstate"]})
        if count:
            accepted[case.form] += 1
        elif case.expected == "refused":
            refused[case.reason] += 1
        else:
            errors[case.sqlstate] += 1
    require(set(accepted) == {"literal", "bind"} and scans > 0, "zero or incomplete actual delegated coverage")
    return {"operation": OPERATION, "cases": len(expected), "accepted_by_form": dict(accepted),
            "accepted": sum(accepted.values()), "provider_scans": scans, "refusals_by_reason": dict(refused),
            "input_errors_by_sqlstate": dict(errors), "native_reference_cases": len(expected),
            "seeds": list(FIXED_SEEDS), "by_case": by_case}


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
    # Record every completed pair before checking the verdict.  An interrupted
    # run retains the completed prefix and cannot manufacture a passing report.
    with (args.output / "cases.jsonl").open("x") as stream:
        for case in corpus:
            record = {"case": case.name, "native": sample(socket, case, "off", files, calibration),
                      "qualified": sample(socket, case, "qualified", files, calibration)}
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
    sys.exit(main())
