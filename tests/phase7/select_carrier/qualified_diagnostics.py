#!/usr/bin/env python3
"""Compare normal executions, with and without the bounded reviewer projection."""

import argparse
import hashlib
import json
import math
import random
import statistics
import struct
import time
from pathlib import Path

from tests.phase7.select_carrier.protocol import (
    assert_error, checked, connect, data_rows, message, one_value, query, send, sql,
)
from tools.phase7.execution_trace import EXECUTION_KEY, build_trace, read_execution
from tools.phase7.qib06.report import receipt_fields


SHOW = "SHOW pg_qi.select_execution_evidence"
CAPACITY = ("SELECT count(DISTINCT a), count(DISTINCT b), count(DISTINCT c), count(DISTINCT d)"
            " FROM cap_capacity_input")
SEED = 10820261231


def raw_record(wire):
    return one_value(wire, SHOW).decode()


def capture(raw, previous=None, benchmark=None):
    key, values, _, _ = read_execution(raw)
    document = {"schema_version": 2, "execution_evidence": raw,
                "previous_identity": previous}
    if benchmark is not None:
        document["benchmark"] = {**{name: None if value is None else str(value) for name, value in benchmark.items()},
                                 "identity": dict(zip(EXECUTION_KEY, key))}
    trace = build_trace(document)
    assert "execution.invalid" not in trace["otherData"]["issues"], raw
    return values, document, trace


def configure(wire, mode, enabled):
    for setting in ("default_transaction_read_only=on", "statement_timeout=0",
                    "plan_cache_mode=force_custom_plan", "duckdb.force_execution=off",
                    "pg_qi.routing_mode=" + mode, "pg_qi.measure_select_stages=" + ("on" if enabled else "off")):
        query(wire, "SET " + setting)


def bind_request(wire):
    statement = b"SELECT count(*) FROM cap_left WHERE k >= $1"
    parse = message(b"P", b"diagnostic\0" + statement + b"\0" + struct.pack("!HI", 1, 23))
    checked(send(wire, parse, message(b"S")), b"I")
    bind = message(b"B", b"\0diagnostic\0" + struct.pack("!HHHIiH", 1, 1, 1, 4, 2, 0))
    return bind + message(b"D", b"P\0") + message(b"E", b"\0" + struct.pack("!I", 0)) + message(b"S")


def exchange(wire, request, origin, scheduled):
    """One client clock, relative to the experiment origin, with no SHOW in the interval."""
    sent = time.monotonic_ns()
    wire.write(request)
    wire.flush()
    replies = []
    first = None
    state = "00000"
    while True:
        header = wire.read(5)
        if len(header) != 5:
            raise EOFError("connection closed before ReadyForQuery")
        kind, length = struct.unpack("!cI", header)
        body = wire.read(length - 4)
        if len(body) != length - 4:
            raise EOFError("incomplete protocol message")
        replies.append((kind, body))
        if kind == b"D" and first is None:
            first = time.monotonic_ns() - sent
        if kind == b"E":
            state = next((field[1:].decode("ascii") for field in body.split(b"\0") if field.startswith(b"C")), "missing")
        if kind == b"Z":
            completed = time.monotonic_ns() - sent
            break
    signature = hashlib.sha256(b"".join(message(kind, body) for kind, body in replies if kind in (b"T", b"D", b"C", b"Z"))).hexdigest()
    return {"scheduled_ns": scheduled - origin, "send_ns": sent - origin,
            "first_row_ns": first, "completion_ns": completed}, {
                "sqlstate": state, "transaction": body.decode("ascii"),
                "rows": len(data_rows(replies)), "protocol_sha256": signature}


def receipt_parity(receipt):
    # Sequence and proposal time vary between backends. All decision facts,
    # exact profile/plan identity and categorical workload context must agree.
    fields = receipt_fields(receipt)
    axes = fields.get("workload", "").split(",")
    return {name: fields.get(name) for name in ("engine", "reason", "eligible", "safe", "beneficial", "delivery",
                                               "provider_scans", "proposals", "invocation", "protocol", "provider",
                                               "plan", "profile")} | {"categorical": [axes[i] for i in (14, 15, 17, 18, 19, 20, 21)] if len(axes) == 22 else None}


def assert_projection(values, receipt):
    fields = receipt_fields(receipt)
    assert values["state"] == "decision" and values["receipt_sequence"] == fields["sequence"], (values, fields)
    for name in ("engine", "reason", "eligible", "safe", "beneficial", "delivery", "provider_scans", "proposals", "invocation", "protocol"):
        assert values[name] == fields[name], (name, values, fields)
    assert values["receipt_plan"] == (fields["plan"] if fields["plan"] != "0" else "na")
    if fields["reason"] in {"selected", "time_completion", "resource_completion"}:
        assert values["provider_plan"] == "redacted" and values["profile_id"] != "na"
        assert values["calibration_stack_id"] != "na" and values["runtime_identity"] != "na"
        assert values["stats_confident"] == values["limits_verified"] == "on"
    if fields["reason"] in {"time_completion", "resource_completion"}:
        assert values["fallback_reason"] == fields["reason"] and values["native_rerun"] == "completed", values
        assert int(values["failed_attempt_ns"]) > 0 and int(values["cleanup_total_ns"]) > 0, values
        assert int(values["executor_end_ns"]) > int(values["executor_start_ns"]), values


def distribution(samples):
    values = sorted(value for value in samples if value is not None)
    if not values:
        return {"planned": len(samples), "n": 0, "missing": len(samples)}
    return {"planned": len(samples), "n": len(values), "missing": len(samples) - len(values),
            "p50": statistics.median(values), "p95": values[math.ceil(.95 * len(values)) - 1],
            "p99": values[math.ceil(.99 * len(values)) - 1], "max": values[-1]}


def summarise(rows):
    cells = {}
    for row in rows:
        cells.setdefault((row["scenario"], row["enabled"]), []).append(row)
    report = {}
    for (scenario, enabled), cell in cells.items():
        outcomes = {}
        for row in cell:
            outcome = row.get("receipt", {}).get("reason", "unobserved")
            outcomes[outcome] = outcomes.get(outcome, 0) + 1
        report[f"{scenario}/{'on' if enabled else 'off'}"] = {
            "planned": len(cell), "errors": sum(row["result"]["sqlstate"] != "00000" for row in cell),
            "missing_enabled_records": sum(row["enabled"] and row["raw"] == "none" for row in cell),
            "disabled_records": sum(not row["enabled"] and row["raw"] == "none" for row in cell), "outcomes": outcomes,
            "first_row_ns": distribution([row["client"]["first_row_ns"] for row in cell]),
            "completion_ns": distribution([row["client"]["completion_ns"] for row in cell]),
            "record_fetch_ns": distribution([row["record_fetch_ns"] for row in cell]),
            "plain_show_ns": distribution([row["plain_show_ns"] for row in cell]),
            "fetch_minus_plain_ns": distribution([row["record_fetch_ns"] - row["plain_show_ns"] for row in cell]),
        }
    for scenario in sorted({row["scenario"] for row in rows}):
        on = {row["pair"]: row for row in cells[scenario, True]}
        off = {row["pair"]: row for row in cells[scenario, False]}
        common = sorted(on.keys() & off.keys())
        report[scenario + "/paired"] = {"pairs": len(common), "completion_delta_ns": distribution([
            on[i]["client"]["completion_ns"] - off[i]["client"]["completion_ns"] for i in common]),
            "first_row_delta_ns": distribution([
                on[i]["client"]["first_row_ns"] - off[i]["client"]["first_row_ns"]
                if on[i]["client"]["first_row_ns"] is not None and off[i]["client"]["first_row_ns"] is not None else None
                for i in common])}
    return report


def fixture_read(socket, scenario, enabled, pair, origin):
    mode = "off" if scenario in {"native", "noop"} else "qualified"
    with connect(socket, timeout=60) as wire:
        configure(wire, mode, enabled)
        if scenario == "refusal":
            query(wire, "SET qi_select_test.stale_build=on")
        elif scenario == "time_fallback":
            query(wire, "SET qi_select_test.budget_delay_ms=1800")
        elif scenario == "resource_fallback":
            query(wire, "SET duckdb.max_memory=8")
        request = bind_request(wire) if scenario == "bind" else sql(
            "SELECT 1" if scenario == "noop" else CAPACITY if scenario == "resource_fallback"
            else "SELECT count(*) FROM cap_left WHERE k >= 2" if scenario == "literal" else "SELECT count(*) FROM cap_left")
        assert raw_record(wire) == "none"
        client, result = exchange(wire, request, origin, time.monotonic_ns())
        start = time.monotonic_ns()
        raw = raw_record(wire)
        fetch = time.monotonic_ns() - start
        start = time.monotonic_ns()
        one_value(wire, "SHOW server_version_num")
        plain = time.monotonic_ns() - start
        receipt = one_value(wire, "SHOW pg_qi.qualified_evidence").decode() if mode == "qualified" else None
        row = {"scenario": scenario, "enabled": enabled, "pair": pair, "client": client, "result": result,
               "raw": raw, "record_fetch_ns": fetch, "plain_show_ns": plain,
               "receipt": receipt_fields(receipt) if receipt is not None else {}, "raw_receipt": receipt}
        return row


def verify_pair(off, on):
    assert off["result"] == on["result"] and on["result"]["sqlstate"] == "00000", (off, on)
    assert off["raw"] == "none", off
    values, document, trace = capture(on["raw"], benchmark=on["client"])
    assert int(values["run_ns"]) <= on["client"]["completion_ns"], on
    assert values["clock"] == "monotonic" and values["native_plan"] == "redacted"
    assert values["first_row_ns"] != "na" and values["sqlstate"] == "00000"
    if on["raw_receipt"] is not None:
        assert receipt_parity(off["raw_receipt"]) == receipt_parity(on["raw_receipt"]), (off, on)
        assert_projection(values, on["raw_receipt"])
        expected = {"literal": "selected", "bind": "selected", "refusal": "calibration",
                    "time_fallback": "time_completion", "resource_fallback": "resource_completion"}[on["scenario"]]
        assert values["reason"] == expected, on
        assert trace["otherData"]["status"] == "complete", trace["otherData"]
    else:
        assert values["state"] == "missing" and values["provider_scans"] == "na" and values["receipt_sequence"] == "0"
    return document, trace


def fixture_benchmark(socket, output, pairs, noop_pairs):
    rng = random.Random(SEED)
    origin = time.monotonic_ns()
    rows = []
    examples = set()
    with (output / "samples.jsonl").open("x") as stream:
        for scenario in ("noop", "native", "literal", "bind", "refusal", "time_fallback", "resource_fallback"):
            count = noop_pairs if scenario == "noop" else pairs
            orders = [[False, True] if i % 2 == 0 else [True, False] for i in range(count)]
            rng.shuffle(orders)
            for i, order in enumerate(orders):
                pair = {}
                for enabled in order:
                    try:
                        row = fixture_read(socket, scenario, enabled, i, origin)
                    except (OSError, EOFError, ValueError) as error:
                        stream.write(json.dumps({"scenario": scenario, "pair": i, "enabled": enabled,
                                                 "status": "transport_error", "error_type": type(error).__name__}) + "\n")
                        stream.flush()
                        raise
                    pair[enabled] = row
                    rows.append(row)
                    stream.write(json.dumps(row, sort_keys=True) + "\n")
                    stream.flush()
                document, trace = verify_pair(pair[False], pair[True])
                if scenario not in examples:
                    examples.add(scenario)
                    (output / f"{scenario}-capture.json").write_text(json.dumps(document, indent=2) + "\n")
                    (output / f"{scenario}-trace.json").write_text(json.dumps(trace, indent=2) + "\n")
    return summarise(rows)


def lifetime(socket):
    with connect(socket, timeout=60) as wire:
        configure(wire, "off", True)
        assert one_value(wire, "SELECT 1") == b"1"
        values, _, _ = capture(raw_record(wire))
        previous = {key: values[key] for key in EXECUTION_KEY}
        assert one_value(wire, "SELECT 2") == b"2"
        raw = raw_record(wire)
        values, document, trace = capture(raw, previous)
        assert "execution.stale_or_gap" not in trace["otherData"]["issues"]
        document["previous_identity"] = {key: values[key] for key in EXECUTION_KEY}
        assert "execution.stale_or_gap" in build_trace(document)["otherData"]["issues"]
        assert raw_record(wire) == raw  # SHOW does not create a SELECT receipt.
        query(wire, "EXPLAIN SELECT 1")
        assert raw_record(wire) == "none"
        assert_error(send(wire, sql("SELECT 1 / (k - k) FROM cap_left WHERE k=1")), b"22012")
        values, _, _ = capture(raw_record(wire))
        assert values["state"] == "failed" and values["sqlstate"] == "22012" and values["provider_scans"] == "na"
        query(wire, "SET pg_qi.routing_mode=qualified")
        query(wire, "SET default_transaction_read_only=off")
        assert_error(send(wire, sql("SELECT 1 / (k - k) FROM cap_left WHERE k=1 FOR UPDATE")), b"22012")
        values, _, _ = capture(raw_record(wire))
        assert values["state"] == "failed" and values["reason"] == "native_executor", values
        query(wire, "SET default_transaction_read_only=on")
        query(wire, "SET pg_qi.routing_mode=off")
        query(wire, "SET pg_qi.measure_select_stages=off")
        assert raw_record(wire) == "none"
        query(wire, "SET pg_qi.measure_select_stages=on")
        assert raw_record(wire) == "none"
        assert one_value(wire, "SELECT 3") == b"3"
        query(wire, "SET ROLE qi_analyst")
        assert_error(send(wire, sql(SHOW)), b"42501")
        query(wire, "RESET ROLE")
        assert raw_record(wire) == "none"
        query(wire, "SET plan_cache_mode=force_generic_plan")
        query(wire, "BEGIN READ ONLY")
        sync = message(b"S")
        parse = message(b"P", b"generic\0SELECT $1::bigint\0" + struct.pack("!HI", 1, 20))
        binds = [message(b"B", name + b"\0generic\0" + struct.pack("!HHHIqH", 1, 1, 1, 8, value, 0))
                 for name, value in ((b"first", 7), (b"second", 8))]
        checked(send(wire, parse, *binds, sync), b"T")
        for name, value in ((b"second", b"8"), (b"first", b"7")):
            execute = message(b"E", name + b"\0" + struct.pack("!I", 0))
            assert data_rows(checked(send(wire, execute, sync), b"T")) == [(value,)]
            v, _, _ = capture(raw_record(wire))
            assert (v["planner_ns"] != "na") == (name == b"first"), v
        query(wire, "ROLLBACK")
        query(wire, "SET pg_qi.routing_mode=qualified")
        query(wire, "BEGIN READ ONLY")
        parse = message(b"P", b"partial\0SELECT k FROM cap_left ORDER BY k\0\0\0")
        bind = message(b"B", b"p\0partial\0\0\0\0\0\0\0")
        execute = message(b"E", b"p\0" + struct.pack("!I", 1))
        checked(send(wire, parse, bind, execute, sync), b"T")
        v, _, _ = capture(raw_record(wire))
        key = {name: v[name] for name in EXECUTION_KEY}
        checked(send(wire, execute, sync), b"T")
        v, _, trace = capture(raw_record(wire), key)
        assert v["state"] == "continuation" and v["receipt_sequence"] == "0", v
        assert "execution.stale_or_gap" not in trace["otherData"]["issues"]
        query(wire, "ROLLBACK")
        # A nested SPI reader can run the client's portal before the client.
        query(wire, "BEGIN READ ONLY")
        query(wire, "DECLARE diagnostic_first NO SCROLL CURSOR FOR SELECT k FROM cap_left WHERE k <= 2")
        query(wire, "DO $$ DECLARE r int; c refcursor := 'diagnostic_first'; BEGIN FETCH c INTO r; END $$")
        assert raw_record(wire) == "none"
        assert len(data_rows(query(wire, "FETCH ALL FROM diagnostic_first"))) == 1
        v, _, _ = capture(raw_record(wire))
        assert v["state"] == "continuation" and v["planner_ns"] == "na" and v["receipt_sequence"] == "0", v
        query(wire, "ROLLBACK")
        query(wire, "DISCARD ALL")
        assert raw_record(wire) == "none"
    return {"freshness": "PASS", "error": "PASS", "role_reset": "PASS", "generic_reverse_bind": "PASS",
            "partial_continuation": "PASS", "nested_first_reader": "PASS", "native_failure_reason": "PASS",
            "toggle_and_discard": "PASS", "explain_only": "PASS"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("socket", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--pairs", type=int, default=1)
    parser.add_argument("--noop-pairs", type=int, default=2)
    args = parser.parse_args()
    assert 1 <= args.pairs <= 100 and 1 <= args.noop_pairs <= 1000
    args.output.mkdir(mode=0o700)
    (args.output / "plan.json").write_text(json.dumps({"schema_version": 1, "seed": SEED,
        "pairs": args.pairs, "noop_pairs": args.noop_pairs,
        "scenarios": ["noop", "native", "literal", "bind", "refusal", "time_fallback", "resource_fallback"]}, indent=2) + "\n")
    report = {"schema_version": 1, "seed": SEED, "planned_pairs": args.pairs, "planned_noop_pairs": args.noop_pairs,
              "fixture": "controlled qualified provider lab; diagnostic samples are excluded from qualification",
              "cells": fixture_benchmark(args.socket, args.output, args.pairs, args.noop_pairs),
              "lifetime": lifetime(args.socket)}
    (args.output / "summary.json").write_text(json.dumps(report, indent=2) + "\n")
    print("Same-run execution evidence, diagnostic parity, raw distributions and lifecycle verified")


if __name__ == "__main__":
    main()
