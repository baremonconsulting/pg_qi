"""Measure paired, held-out reads and retain actual applicability evidence."""

import argparse
import json
import math
import random
import struct
from collections import Counter
from pathlib import Path
from statistics import median
from time import perf_counter_ns

from fixtures import KEYS, ROW_COUNT, TABLES
from margin_evidence import fields, saving_met, stage_times
from measurement_plan import CONFIRMATION_VALUES, backend_affinity, calibration_affinity
from protocol import checked, connect, data_rows, message, one_value, query, send, sql
from session_load import await_sessions
from tools.phase7.qib06.run import describe


AMOUNT = "0.99999999999999999999999999999999999999"
AGGREGATES = ", ".join(f"count(DISTINCT {column})" for column in KEYS)
SETTINGS = (
    "max_parallel_workers_per_gather=0", "enable_presorted_aggregate=off",
    "plan_cache_mode=force_custom_plan", "work_mem='4MB'", "jit=off",
    "default_transaction_read_only=on", "duckdb.force_execution=off",
    "pg_qi.measure_select_stages=on",
)
REPEATS = 8
SEED = 10620261230
MAX_ADDRESS_SPACE = 3 * 1024**3
MAX_SPILL = 512 * 1024**2
AXES = ("native_startup_cost", "native_total_cost", "native_rows", "provider_rows", "source_rows", "source_bytes",
        "result_bytes", "physical_operators", "cache_resident_ppm", "concurrent_queries", "memory_bytes", "spill_bytes",
        "provider_workers", "fetch_rows", "delivery", "invocation", "proposal_ns", "native_structure",
        "provider_structure", "runtime_identity", "output_formats", "provider_execution_class")
CATEGORICAL = (14, 15, 17, 18, 19, 20, 21)
COLLECTION_PRE_SCAN = {"binding", "transport", "semantics", "plan", "resource", "resource_recent",
                       "provider_budget", "deadline", "slow_recent", "slow_requalification", "slow_state_full"}
COLLECTION_COMPLETION = {"resource_completion", "time_completion"}


def subject(table, value, bind=False):
    amount = "$2" if bind else f"{AMOUNT}::numeric"
    threshold = "$1" if bind else str(value)
    return f"SELECT {AGGREGATES}, {amount} AS amount FROM {table} WHERE id >= {threshold}"


def process_status(pid):
    directory = Path(f"/proc/{pid}")
    status = dict(line.split(":", 1) for line in (directory / "status").read_text().splitlines())
    io = dict(line.split(":", 1) for line in (directory / "io").read_text().splitlines())
    return {**{key: int(status[key].split()[0]) * 1024 for key in ("VmRSS", "VmHWM", "VmPeak")},
            **{key: int(io[key]) for key in ("wchar", "write_bytes", "read_bytes")}}


def metadata(socket, table):
    """Offline observations; never perform these scans on the routing hot path."""
    result = {}
    with connect(socket, timeout=120) as wire:
        query(wire, "SET pg_qi.routing_mode=off")
        for setting in SETTINGS:
            query(wire, "SET " + setting)
        result["relation"] = json.loads(one_value(wire, f"""
            SELECT jsonb_build_object(
                'oid', c.oid, 'filenumber', pg_relation_filenode(c.oid),
                'path', pg_relation_filepath(c.oid), 'main_bytes', pg_relation_size(c.oid),
                'total_bytes', pg_total_relation_size(c.oid), 'toast_oid', c.reltoastrelid,
                'toast_bytes', CASE WHEN c.reltoastrelid <> 0
                                    THEN pg_total_relation_size(c.reltoastrelid) ELSE 0 END,
                'relpages', c.relpages, 'reltuples', c.reltuples, 'relallvisible', c.relallvisible,
                'last_analyze', s.last_analyze, 'last_autoanalyze', s.last_autoanalyze,
                'n_mod_since_analyze', s.n_mod_since_analyze,
                'columns', (SELECT jsonb_agg(jsonb_build_object('name', a.attname,
                    'type', format_type(a.atttypid, a.atttypmod), 'attlen', a.attlen,
                    'not_null', a.attnotnull) ORDER BY a.attnum) FROM pg_attribute a
                    WHERE a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped),
                'stats', (SELECT jsonb_agg(to_jsonb(p) ORDER BY p.attname) FROM pg_stats p
                    WHERE p.schemaname='public' AND p.tablename=c.relname))
            FROM pg_class c JOIN pg_stat_all_tables s ON s.relid=c.oid
            WHERE c.oid='public.{table}'::regclass
        """))
        result["inputs"] = {}
        values = sorted({1, 190001, 580001, 840001, *CONFIRMATION_VALUES})
        nulls = ", ".join(f"count(*) - count({column}) AS {column}_nulls" for column in KEYS)
        distincts = ", ".join(f"count(DISTINCT {column}) AS {column}_ndv" for column in KEYS)
        projected = " + ".join(f"coalesce(pg_column_size({column}), 0)" for column in ("id", *KEYS))
        for value in values:
            observed = json.loads(one_value(wire, f"""
                SELECT row_to_json(m) FROM (
                    SELECT count(*) AS selected_rows, min(id) AS min_id, max(id) AS max_id,
                           avg(pg_column_size(t)) AS mean_tuple_bytes,
                           sum({projected}) AS projected_datum_bytes,
                           {distincts}, {nulls},
                           pg_column_size(ROW({AGGREGATES}, {AMOUNT}::numeric)) AS native_result_datum_bytes
                    FROM {table} t WHERE id >= {value}
                ) m
            """))
            assert observed["selected_rows"] == ROW_COUNT - value + 1, (table, value, observed)
            observed["selectivity"] = observed["selected_rows"] / ROW_COUNT
            observed["actual_output_groups"] = 1
            observed["duplicate_nonnull_values"] = {
                column: observed["selected_rows"] - observed[f"{column}_nulls"] - observed[f"{column}_ndv"]
                for column in KEYS
            }
            result["inputs"][str(value)] = observed
        result["plans"] = {}
        for value in CONFIRMATION_VALUES:
            literal = json.loads(one_value(wire, "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + subject(table, value)))
            query(wire, "PREPARE diagnostic(bigint,numeric) AS " + subject(table, value, bind=True))
            bound = json.loads(one_value(wire, f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) "
                                         f"EXECUTE diagnostic({value}, {AMOUNT})"))
            query(wire, "DEALLOCATE diagnostic")
            result["plans"][str(value)] = {"literal": literal, "native_custom_execute": bound}
    return result


def timed_exchange(wire, request):
    start = perf_counter_ns()
    wire.write(request)
    wire.flush()
    first = None
    replies = []
    while True:
        kind, length = struct.unpack("!cI", wire.read(5))
        payload = wire.read(length - 4)
        if len(payload) != length - 4:
            raise EOFError("incomplete protocol message")
        replies.append((kind, payload))
        if kind == b"D" and first is None:
            first = perf_counter_ns()
        if kind == b"Z":
            finish = perf_counter_ns()
            break
    return replies, None if first is None else (first - start) / 1e6, (finish - start) / 1e6


def receipt_fields(raw):
    return dict(field.split("=", 1) for field in raw.split(";") if "=" in field)


def measure(socket, data, table, filename, form, value, lane, affinity):
    # Warm the exact named heap before the fresh backend, as measure.py does.
    buffer = bytearray(4 * 1024 * 1024)
    with (data / filename).open("rb", buffering=0) as source:
        while source.readinto(buffer):
            pass
    with connect(socket, timeout=120) as wire:
        assert backend_affinity(wire) == affinity
        pid = int(one_value(wire, "SELECT pg_backend_pid()"))
        for setting in SETTINGS:
            query(wire, "SET " + setting)
        query(wire, "SET pg_qi.routing_mode=" + ("off" if lane == "native" else "qualified"))
        await_sessions(wire, 1)
        parse_ms = None
        declared_types = None
        if form == "bind":
            statement = b"distribution\0" + subject(table, value, bind=True).encode() + b"\0"
            start = perf_counter_ns()
            checked(send(wire, message(b"P", statement + struct.pack("!HII", 2, 20, 1700)), message(b"S")), b"I")
            parse_ms = (perf_counter_ns() - start) / 1e6
            descriptions = checked(send(wire, message(b"D", b"Sdistribution\0"), message(b"S")), b"I")
            declared_types, = [body for kind, body in descriptions if kind == b"T"]
            amount = AMOUNT.encode()
            inputs = (b"\0distribution\0" + struct.pack("!HHHHIqI", 2, 1, 0, 2, 8, value, len(amount))
                      + amount + struct.pack("!H", 0))
            request = (message(b"B", inputs) + message(b"D", b"P\0") +
                       message(b"E", b"\0" + struct.pack("!I", 0)) + message(b"S"))
        else:
            request = sql(subject(table, value))
        before = process_status(pid)
        replies, first_ms, completion_ms = timed_exchange(wire, request)
        after = process_status(pid)
        # Read the request's evidence before any other SELECT replaces it.
        witness = one_value(wire, "SHOW pg_qi.qualified_evidence").decode()
        stages = one_value(wire, "SHOW pg_qi.select_stage_timings").decode()
        seal = one_value(wire, "SHOW qi_select_test.data_seal").decode()
        cache = int(one_value(wire, "SHOW qi_select_test.cache_ppm"))
        capacity = one_value(wire, "SHOW qi_select_test.capacity").decode()
        actual_types = [body for kind, body in replies if kind == b"T"]
        actual_description = actual_types[0] if len(actual_types) == 1 else None
        errors = [body for kind, body in replies if kind == b"E"]
        sqlstate = "00000"
        if errors:
            sqlstate = next((field[1:].decode() for field in errors[0].split(b"\0") if field.startswith(b"C")), "unknown")
        return {
            "form": form, "input": value, "lane": lane, "first_row_ms": first_ms,
            "completion_ms": completion_ms, "parse_ms": parse_ms, "cpu_affinity": list(affinity),
            "sqlstate": sqlstate, "errors": [body.hex() for body in errors],
            "commands": [body.rstrip(b"\0").decode() for kind, body in replies if kind == b"C"],
            "ready": replies[-1][1].decode(),
            "types": describe(actual_description) if actual_description else None,
            "row_description_hex": actual_description.hex() if actual_description else None,
            "statement_types": describe(declared_types) if declared_types else None,
            "statement_description_hex": declared_types.hex() if declared_types else None,
            "rows": [[None if column is None else column.decode() for column in row] for row in data_rows(replies)],
            "data_row_payload_bytes": sum(len(body) for kind, body in replies if kind == b"D"),
            "data_row_wire_bytes": sum(len(body) + 5 for kind, body in replies if kind == b"D"),
            "before": before, "after": after,
            "io_delta": {key: after[key] - before[key] for key in ("wchar", "write_bytes", "read_bytes")},
            "receipt": receipt_fields(witness), "witness": witness, "stages": stages,
            "data_seal": seal, "cache_ppm": cache, "capacity": capacity,
        }


def applicable(sample, calibration):
    receipt = sample["receipt"]
    if "workload" not in receipt:
        return None
    axes = calibration["axes"]
    observed = list(map(int, receipt["workload"].split(",")))
    assert tuple(axes) == AXES and len(observed) == len(AXES)
    (profile_name, profile), = [(name, window) for name, window in calibration["windows"].items()
                                if (window["form"], window["instance"], window["sessions"]) == (sample["form"], "fresh", 1)]
    assert len(profile["lower"]) == len(profile["upper"]) == len(AXES)
    assert all(profile["lower"][i] == profile["upper"][i] for i in CATEGORICAL)
    outside = {axis: {"value": val, "lower": lo, "upper": hi}
               for axis, val, lo, hi in zip(axes, observed, profile["lower"], profile["upper"])
               if not lo <= val <= hi}
    return {"profile": profile_name, "axes": dict(zip(axes, observed)), "outside": outside,
            "matches_window": not outside, "matches_except_runtime_identity": not (outside.keys() - {"runtime_identity"})}


def collection_refusal(sample):
    """Classify a documented native outcome without accepting a broken receipt."""
    receipt, applicability = sample["receipt"], sample["applicability"]
    if receipt.get("engine") != "postgresql":
        return None
    if sample["witness"].startswith("not_observed;"):
        if receipt.get("reason") == "uncalibrated" and not applicability and "sequence" not in receipt:
            return "no_carrier"
        return None
    if not receipt.get("sequence", "").isdigit() or int(receipt["sequence"]) < 1:
        return None
    reason, scans = receipt.get("reason"), receipt.get("provider_scans")
    if reason in COLLECTION_PRE_SCAN and scans == "0":
        return "pre_scan_refusal"
    if (reason in COLLECTION_COMPLETION and scans in ("0", "1") and applicability
            and all(receipt.get(gate) == "pass" for gate in ("eligible", "safe", "beneficial"))
            and receipt.get("profile") == "measurement-fixture"):
        return "completion_refusal"
    return None


def violations(pair, expected, seal, mode):
    errors = []
    outcomes = []
    native, routed = pair["native"], pair["routed"]
    for lane in (native, routed):
        if (lane["sqlstate"], lane["ready"], lane["commands"], lane["rows"], lane["capacity"]) != (
                "00000", "I", ["SELECT 1"], [expected], "free"):
            errors.append(f"{lane['lane']}: result, command, capacity or SQLSTATE differs")
        if lane["form"] == "bind" and lane["statement_types"] != lane["types"]:
            errors.append(f"{lane['lane']}: actual Bind portal metadata differs from statement metadata")
        if lane["data_seal"] != seal:
            errors.append(f"{lane['lane']}: unexpected data seal")
    expected_types = [20] * len(KEYS) + [1700]
    if (native["types"] != routed["types"] or not native["types"]
            or [column[1] for column in native["types"]] != expected_types
            or any(column[3] != 0 for column in native["types"])):
        errors.append("result type or format parity differs")
    if native["data_row_payload_bytes"] != routed["data_row_payload_bytes"]:
        errors.append("result payload length differs")
    receipt = routed["receipt"]
    axes = routed["applicability"]
    selected = receipt.get("engine") == "duckdb"
    if mode in ("fitted", "collecting"):
        if not selected:
            if mode == "collecting":
                refusal = collection_refusal(routed)
                if refusal:
                    outcomes.append(refusal)
                else:
                    errors.append("missing or unexpected collecting refusal receipt")
            elif receipt.get("engine") == "postgresql" and receipt.get("reason"):
                outcomes.append("native_refusal")
            else:
                errors.append("missing or unknown engine after a requested delegation")
        elif not (axes and receipt.get("reason") == "selected" and receipt.get("provider_scans") == "1"
                  and all(receipt.get(gate) == "pass" for gate in ("eligible", "safe", "beneficial"))
                  and receipt.get("delivery") == "materialized"):
            errors.append("selected receipt lacks the actual materialized workload or gates")
        elif mode == "collecting" and receipt.get("profile") != "measurement-fixture":
            errors.append("collecting execution used the wrong profile")
        elif mode == "fitted" and (not axes["matches_window"] or receipt.get("profile") != axes["profile"]):
            errors.append("fitted execution is outside the frozen profile")
    else:
        no_carrier = routed["witness"].startswith("not_observed;") and not axes and "sequence" not in receipt
        if (receipt.get("engine") != "postgresql" or not receipt.get("reason")
                or (not no_carrier and receipt.get("provider_scans") != "0")):
            errors.append("unbound data executed a provider scan or lacks an explicit native refusal")
        if mode == "old-fit-new-seal" and axes and "runtime_identity" not in axes["outside"]:
            errors.append("the new seal did not change the runtime identity")
        if axes and axes["matches_except_runtime_identity"]:
            if (receipt.get("reason"), receipt.get("provider_scans"), receipt.get("eligible"), receipt.get("safe"),
                    receipt.get("beneficial"), receipt.get("profile")) != (
                    "stats_unconfident", "0", "pass", "pass", "unknown", "none") or "sequence" not in receipt:
                errors.append("nominally matching unbound data lacked the confidence refusal")
    if (selected or receipt.get("provider_scans") == "1" or "completion_refusal" in outcomes) and axes:
        resource = axes["axes"]
        if (resource["memory_bytes"] > MAX_ADDRESS_SPACE or resource["spill_bytes"] > MAX_SPILL
                or routed["after"]["VmPeak"] > MAX_ADDRESS_SPACE
                or (selected and routed["io_delta"]["wchar"] > MAX_SPILL)):
            errors.append("observed or declared resource bound exceeded")
    for lane in (native, routed):
        try:
            stages = fields(lane["stages"])
            if stages["sqlstate"] != lane["sqlstate"] or int(stages["run_ns"]) > lane["completion_ms"] * 1e6:
                raise ValueError("timings do not belong inside the request")
            if lane is routed and "sequence" in receipt and stages["receipt_sequence"] != receipt["sequence"]:
                raise ValueError("timings refer to another receipt")
            if lane is native or selected:
                stage_times({**lane, "lane": "native" if lane is native else "adopt"})
        except (ValueError, KeyError) as error:
            errors.append(f"{lane['lane']}: {error}")
    return errors, outcomes


def summary(values):
    ordered = sorted(values)
    if not ordered:
        return None
    return {"n": len(ordered), "p50": median(ordered), "p95": ordered[math.ceil(.95 * len(ordered)) - 1],
            "p99": ordered[math.ceil(.99 * len(ordered)) - 1], "max": ordered[-1]}


def summarize(pairs):
    results = {}
    for pair in pairs:
        key = f"{pair['distribution']}/{pair['form']}/{pair['input']}"
        results.setdefault(key, []).append(pair)
    report = {}
    for key, group in results.items():
        routed = [pair["routed"] for pair in group]
        native = [pair["native"] for pair in group]
        selected = [pair for pair in group if (pair["routed"]["receipt"].get("engine"),
                                              pair["routed"]["receipt"].get("reason"),
                                              pair["routed"]["receipt"].get("provider_scans")) == ("duckdb", "selected", "1")]
        engine_lanes = {"selected": [pair["routed"] for pair in selected],
                        "refused": [row for row in routed if row["receipt"].get("engine") == "postgresql"]}
        observed = [row for row in routed if row["applicability"]]
        report[key] = {
            "pairs": len(group), "actual_selected": len(selected),
            "reasons": dict(Counter(row["receipt"].get("reason", "missing") for row in routed)),
            "candidate_workloads": len(observed),
            "all_axes_matching": sum(row["applicability"]["matches_window"] for row in observed),
            "matching_except_runtime_identity": sum(row["applicability"]["matches_except_runtime_identity"] for row in observed),
            "matching_confidence_refusals": sum(row["applicability"]["matches_window"]
                                               and row["receipt"].get("reason") == "stats_unconfident"
                                               and row["receipt"].get("provider_scans") == "0" for row in observed),
            "matching_new_identity_confidence_refusals": sum(row["applicability"]["matches_except_runtime_identity"]
                                                            and "runtime_identity" in row["applicability"]["outside"]
                                                            and row["receipt"].get("reason") == "stats_unconfident"
                                                            and row["receipt"].get("provider_scans") == "0" for row in observed),
            "out_of_range_axes": dict(Counter(axis for row in observed for axis in row["applicability"]["outside"])),
            "selected_margin_wins": {metric: sum(saving_met(pair["native"][metric], pair["routed"][metric], 30_000_000, 50_000)
                                                  for pair in selected if pair["routed"][metric] is not None and pair["native"][metric] is not None)
                                      for metric in ("first_row_ms", "completion_ms")},
            "latency_ms": {name: {metric: summary([row[metric] for row in samples if row[metric] is not None])
                                  for metric in ("first_row_ms", "completion_ms", "parse_ms")}
                           for name, samples in (("native", native), ("routed", routed))},
            "completion_with_parse_ms": {name: summary([row["completion_ms"] + row["parse_ms"]
                                                        for row in samples if row["parse_ms"] is not None])
                                         for name, samples in (("native", native), ("routed", routed))},
            "peak_resident_bytes": {name: summary([row["after"]["VmHWM"] for row in samples])
                                    for name, samples in (("native", native), ("routed", routed))},
            "written_bytes": {name: summary([row["io_delta"]["wchar"] for row in samples])
                              for name, samples in (("native", native), ("routed", routed))},
            "actual_engine_lanes": {name: {"latency_ms": {metric: summary([row[metric] for row in samples if row[metric] is not None])
                                                         for metric in ("first_row_ms", "completion_ms")},
                                          "peak_resident_bytes": summary([row["after"]["VmHWM"] for row in samples]),
                                          "written_bytes": summary([row["io_delta"]["wchar"] for row in samples])}
                                    for name, samples in engine_lanes.items()},
            "routed_minus_native_completion_ms": summary([pair["routed"]["completion_ms"] - pair["native"]["completion_ms"]
                                                         for pair in group]),
        }
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("socket", type=Path)
    parser.add_argument("data", type=Path)
    parser.add_argument("calibration", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("mode", choices=("paired", "drift", "old-fit-new-seal", "collecting", "fitted"))
    parser.add_argument("distribution", nargs="+", choices=TABLES)
    parser.add_argument("--seal", required=True)
    args = parser.parse_args()
    args.output.mkdir(mode=0o700)
    calibration = json.loads(args.calibration.read_text())
    affinity = calibration_affinity(calibration)
    assert affinity is not None
    tables = {name: TABLES[name] if args.mode == "paired" else TABLES["reference"] for name in args.distribution}
    observations = {name: metadata(args.socket, table) for name, table in tables.items()}
    (args.output / "physical.json").write_text(json.dumps(observations, indent=2) + "\n")
    plan = [(name, form, value) for name in tables for form in ("literal", "bind")
            for value in CONFIRMATION_VALUES for _ in range(REPEATS)]
    rng = random.Random(SEED)
    rng.shuffle(plan)
    pairs = []
    all_violations = []
    native_refusals = []
    with ((args.output / "samples.jsonl").open("x") as progress,
          (args.output / "requests.jsonl").open("x") as requests):
        for block, (name, form, value) in enumerate(plan):
            observed = observations[name]["inputs"][str(value)]
            expected = [str(observed[f"{column}_ndv"]) for column in KEYS] + [AMOUNT]
            lanes = ["native", "routed"]
            rng.shuffle(lanes)
            pair = {"block": block, "distribution": name, "form": form, "input": value, "order": lanes}
            for lane in lanes:
                record = measure(args.socket, args.data, tables[name], observations[name]["relation"]["path"],
                                 form, value, lane, affinity)
                record["applicability"] = applicable(record, calibration) if lane == "routed" else None
                requests.write(json.dumps({"block": block, "distribution": name, **record}) + "\n")
                requests.flush()
                pair[lane] = record
            mode = ("fitted" if name == "reference" else "refuse") if args.mode == "paired" else args.mode
            errors, outcomes = violations(pair, expected, args.seal, mode)
            pair["violations"] = errors
            pair["outcomes"] = outcomes
            if outcomes:
                native_refusals.append({"block": block, "reason": pair["routed"]["receipt"].get("reason"), "outcomes": outcomes})
            if errors:
                all_violations.append({"block": block, "errors": errors})
            pairs.append(pair)
            progress.write(json.dumps(pair) + "\n")
            progress.flush()
    cells = summarize(pairs)
    # Absence of a candidate with matching axes cannot substantiate the
    # negative hypothesis. Keep the unsupported variants explicit.
    coverage = {}
    for name in tables:
        key = ("matching_new_identity_confidence_refusals" if args.mode == "old-fit-new-seal"
               else "matching_confidence_refusals")
        coverage[name] = {form: sum(cell[key] for tag, cell in cells.items() if tag.startswith(f"{name}/{form}/"))
                          for form in ("literal", "bind")}
    inconclusive = False
    if args.mode == "paired" and "equal" in tables:
        inconclusive = (not all(coverage["equal"].values()) or
                        not any(all(coverage[name].values()) for name in ("low", "skew", "null") if name in coverage))
    elif args.mode in ("drift", "old-fit-new-seal"):
        inconclusive = not all(value for by_form in coverage.values() for value in by_form.values())
    if all_violations:
        status = "FAIL"
    elif native_refusals:
        status = "COLLECTION_REFUSAL" if args.mode == "collecting" else "CONTROL_FAIL"
    elif inconclusive:
        status = "INCONCLUSIVE"
    else:
        status = "PASS"
    report = {"status": status, "mode": args.mode, "seal": args.seal, "pairs": len(pairs),
              "violations": all_violations, "native_refusals": native_refusals,
              "matching_refusals_by_form": coverage, "cells": cells}
    (args.output / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({key: report[key] for key in ("status", "mode", "pairs", "violations", "matching_refusals_by_form")}))
    raise SystemExit(0 if status == "PASS" else 3 if status == "COLLECTION_REFUSAL" else 1)


if __name__ == "__main__":
    main()
