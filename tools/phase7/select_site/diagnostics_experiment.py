#!/usr/bin/env python3
"""Paired diagnostic overhead on a separately confirmed, sealed reference site."""

import argparse
import json
import random
import struct
import time
from pathlib import Path

from measurement_plan import CONFIRMATION_VALUES, backend_affinity, calibration_affinity
from sample import AMOUNT, SETTINGS, subject
from session_load import await_sessions
from tests.phase7.select_carrier.protocol import checked, connect, message, one_value, query, send, sql
from tests.phase7.select_carrier.qualified_diagnostics import (
    capture, exchange, raw_record, receipt_parity, assert_projection, summarise, timed_fetch, verify_sample,
)
from tools.phase7.qib06.report import receipt_fields


SEED = 10820261231
VALUE = CONFIRMATION_VALUES[0]


def request(wire, form):
    if form == "noop":
        return sql("SELECT 1")
    if form == "literal":
        return sql(subject("comparison_heap", VALUE))
    parse = message(b"P", b"diagnostic\0" + subject("comparison_heap", VALUE, bind=True).encode() + b"\0"
                    + struct.pack("!HII", 2, 20, 1700))
    checked(send(wire, parse, message(b"S")), b"I")
    amount = AMOUNT.encode()
    bind = message(b"B", b"\0diagnostic\0" + struct.pack("!HHHHIqI", 2, 1, 0, 2, 8, VALUE, len(amount))
                   + amount + struct.pack("!H", 0))
    return bind + message(b"D", b"P\0") + message(b"E", b"\0" + struct.pack("!I", 0)) + message(b"S")


def read(output, calibration, heap, form, mode, enabled, pair, origin):
    # The reference's fresh-instance, one-session, warm-cache cell.
    buffer = bytearray(4 * 1024 * 1024)
    with heap.open("rb", buffering=0) as source:
        while source.readinto(buffer):
            pass
    with connect(output / "socket", timeout=120) as wire:
        affinity = backend_affinity(wire)
        assert affinity == calibration_affinity(calibration)
        for setting in SETTINGS:
            if not setting.startswith("pg_qi.measure_select_stages="):
                query(wire, "SET " + setting)
        query(wire, "SET pg_qi.routing_mode=" + mode)
        await_sessions(wire, 1)
        payload = request(wire, form)
        query(wire, "SET pg_qi.measure_select_stages=" + ("on" if enabled else "off"))
        assert raw_record(wire) == "none"
        client, result = exchange(wire, payload, origin, time.monotonic_ns())
        raw, fetch, plain, fetch_order = timed_fetch(wire, pair)
        receipt = one_value(wire, "SHOW pg_qi.qualified_evidence").decode() if mode == "qualified" else None
        return {"scenario": mode + "/" + form, "enabled": enabled, "pair": pair, "client": client,
                "result": result, "record_fetch_ns": fetch, "plain_show_ns": plain, "fetch_order": fetch_order, "raw": raw,
                "raw_receipt": receipt, "receipt": receipt_fields(receipt) if receipt is not None else {},
                "seal": one_value(wire, "SHOW qi_select_test.data_seal").decode(),
                "capacity": one_value(wire, "SHOW qi_select_test.capacity").decode(), "affinity": list(affinity)}


def check_pair(pair, calibration):
    off, on = pair[False], pair[True]
    assert off["scenario"] == on["scenario"] and off["pair"] == on["pair"]
    qualified = on["scenario"].startswith("qualified/")
    for row in (off, on):
        verify_sample(row, qualified)
    assert off["result"] == on["result"] and on["result"]["sqlstate"] == "00000", pair
    assert off["raw"] == "none" and on["raw"] != "none", pair
    for row in (off, on):
        assert row["seal"] == calibration["data_seal_sha256"] and row["capacity"] == "free", row
    value, document, trace = capture(on["raw"], benchmark=on["client"])
    assert value["clock"] == "monotonic" and int(value["run_ns"]) <= on["client"]["completion_ns"], on
    assert value["first_row_ns"] != "na", on
    if qualified:
        assert receipt_parity(off["raw_receipt"]) == receipt_parity(on["raw_receipt"]), pair
        assert_projection(value, on["raw_receipt"])
        assert (value["engine"], value["reason"], value["provider_scans"]) == ("duckdb", "selected", "1"), pair
        form = on["scenario"].split("/", 1)[1]
        for row in (off, on):
            receipt = row["receipt"]
            window = calibration["windows"][receipt["profile"]]
            assert (window["form"], window["instance"], window["sessions"]) == (form, "fresh", 1), row
            axes = [int(axis) for axis in receipt["workload"].split(",")]
            assert axes[8] >= 900000 and axes[9] == 1, row
            assert all(lower <= value <= upper for lower, value, upper in zip(window["lower"], axes, window["upper"], strict=True)), row
        assert trace["otherData"]["status"] == "complete", trace["otherData"]
    else:
        assert value["state"] == "missing" and value["receipt_sequence"] == "0", on
    return document, trace


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--pairs", type=int, default=8)
    parser.add_argument("--noop-pairs", type=int, default=64)
    args = parser.parse_args()
    assert 1 <= args.pairs <= 100 and 1 <= args.noop_pairs <= 1000
    calibration = json.loads((args.base / "calibration.json").read_text())
    heap = args.output / "data" / json.loads((args.base / "seal-binding.json").read_text())["relation_path"]
    rng = random.Random(SEED)
    cases = [("off", "noop", args.noop_pairs), ("off", "literal", args.pairs), ("off", "bind", args.pairs),
             ("qualified", "literal", args.pairs), ("qualified", "bind", args.pairs)]
    plan = {"schema_version": 1, "seed": SEED, "value": VALUE, "instance": "fresh", "sessions": 1,
            "scope": "diagnostic-only, independently confirmed reference; no profiling or forcing",
            "seal": calibration["data_seal_sha256"], "cases": cases}
    (args.output / "plan.json").write_text(json.dumps(plan, indent=2) + "\n")
    origin = time.monotonic_ns()
    rows = []
    references = {}
    with (args.output / "samples.jsonl").open("x") as stream:
        for mode, form, count in cases:
            orders = [[False, True] if i % 2 == 0 else [True, False] for i in range(count)]
            rng.shuffle(orders)
            for i, order in enumerate(orders):
                pair = {}
                for enabled in order:
                    try:
                        row = read(args.output, calibration, heap, form, mode, enabled, i, origin)
                    except (OSError, EOFError, ValueError) as error:
                        stream.write(json.dumps({"scenario": mode + "/" + form, "pair": i, "enabled": enabled,
                                                 "status": "transport_error", "error_type": type(error).__name__}) + "\n")
                        stream.flush()
                        raise
                    rows.append(row)
                    pair[enabled] = row
                    stream.write(json.dumps(row, sort_keys=True) + "\n")
                    stream.flush()
                document, trace = check_pair(pair, calibration)
                reference = pair[False]["result"]
                if mode == "off":
                    references[form] = reference
                else:
                    assert references[form] == reference, (form, references[form], reference)
                if i == 0:
                    (args.output / f"{mode}-{form}-capture.json").write_text(json.dumps(document, indent=2) + "\n")
                    (args.output / f"{mode}-{form}-trace.json").write_text(json.dumps(trace, indent=2) + "\n")
    (args.output / "summary.json").write_text(json.dumps(dict(plan, cells=summarise(rows)), indent=2) + "\n")
    print("Sealed reference: selected literal and custom Bind parity and separate diagnostic overhead PASS")


if __name__ == "__main__":
    main()
