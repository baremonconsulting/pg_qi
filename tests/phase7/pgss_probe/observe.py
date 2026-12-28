"""Check real qualified SELECT attribution through pg_stat_statements."""

import argparse
import json
from pathlib import Path
from time import perf_counter_ns

from tests.phase7.select_carrier.protocol import connect, data_rows, one_value, query
from tests.phase7.select_carrier.qualified_timings import configure, evidence, observation, read
from tools.phase7.qib06 import run


STATS = """SELECT queryid, calls, plans, rows, total_plan_time, total_exec_time
FROM pg_stat_statements WHERE toplevel AND dbid=(SELECT oid FROM pg_database
WHERE datname=current_database()) AND userid=(SELECT oid FROM pg_roles WHERE rolname=current_user)
AND query LIKE 'SELECT count(DISTINCT aa),%' AND query LIKE '%comparison_heap%'"""
FORMS = ("analytic_literal", "analytic_bind")


def result_identity(result):
    return {key: result[key] for key in ("types", "row_count", "rows_sha256", "sqlstate", "transaction")}


def stats(wire):
    rows = data_rows(query(wire, STATS))
    assert len(rows) == 1, rows
    queryid, calls, plans, count, plan, execution = rows[0]
    return {"queryid": int(queryid), "calls": int(calls), "plans": int(plans),
            "rows": int(count), "plan_ms": float(plan), "execution_ms": float(execution)}


def sample(socket, form, mode, track, planning, repeats=3, expect_native=False):
    with connect(socket, timeout=120) as wire:
        query(wire, f"SET pg_stat_statements.track='{track}'")
        query(wire, f"SET pg_stat_statements.track_planning={'on' if planning else 'off'}")
        one_value(wire, "SELECT pg_stat_statements_reset()")
        configure(wire, mode, True)
        results = []
        for i in range(repeats):
            previous_plan_id = int(one_value(wire, "SHOW pg_qi.qualified_plan_id"))
            start = perf_counter_ns()
            result = read(wire, form) if i == 0 else run.perform(wire, [form, run.SMOKE_THRESHOLD])
            elapsed = perf_counter_ns() - start
            stages = observation(wire)
            result = result_identity(result)
            if mode == "qualified" and not expect_native:
                assert int(one_value(wire, "SHOW pg_qi.qualified_plan_id")) == previous_plan_id + 1
            assert result["sqlstate"] == "00000" and result["row_count"] == 1, result
            results.append({"result": result, "client_ns": elapsed, "stages": stages,
                            "receipt": evidence(wire) if mode == "qualified" else None})
        counters = stats(wire)
        assert counters["queryid"] != 0 and counters["calls"] == counters["rows"] == repeats, counters
        assert counters["plans"] == (repeats if planning else 0), counters
        assert counters["execution_ms"] > 0 and counters["plan_ms"] >= 0, counters
        return {"stats": counters, "executions": results}


def positive_control(socket):
    with connect(socket, timeout=120) as wire:
        configure(wire, "qualified", True)
        result = result_identity(read(wire, "analytic_literal"))
        receipt = evidence(wire)
    observed = {"result": result, "receipt": receipt}
    print(json.dumps(observed), flush=True)
    assert result["sqlstate"] == "00000" and receipt.get("engine") == "duckdb" and int(receipt["provider_scans"]) > 0, observed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("socket", type=Path)
    parser.add_argument("--baseline", action="store_true")
    parser.add_argument("--expect-native", action="store_true",
                        help="Check native refusal with an unsupported preload chain")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--track", choices=("top", "all"), default="top")
    parser.add_argument("--planning", action="store_true")
    args = parser.parse_args()
    if args.baseline:
        positive_control(args.socket)
        return
    assert args.repeats > 0
    actual = {}
    for form in FORMS:
        native = sample(args.socket, form, "off", args.track, args.planning, args.repeats)
        qualified = sample(args.socket, form, "qualified", args.track, args.planning, args.repeats, args.expect_native)
        actual[form] = {"native": native, "qualified": qualified}
        assert native["stats"]["queryid"] == qualified["stats"]["queryid"], actual
        assert [x["result"] for x in native["executions"]] == [x["result"] for x in qualified["executions"]], actual
    print(json.dumps(actual, indent=2, sort_keys=True), flush=True)
    for form, lanes in actual.items():
        delegated = lanes["qualified"]
        for sample_result in delegated["executions"]:
            receipt = sample_result["receipt"]
            if args.expect_native:
                assert receipt.get("engine") == "postgresql", (form, receipt)
                assert int(receipt.get("proposals", 0)) == int(receipt.get("provider_scans", 0)) == 0, receipt
                assert sample_result["stages"]["provider_ns"] == "na", sample_result
                continue
            assert receipt.get("engine") == "duckdb" and int(receipt["provider_scans"]) > 0, (form, receipt)
            assert receipt["eligible"] == receipt["safe"] == receipt["beneficial"] == "pass", receipt
        if args.expect_native:
            continue
        provider_ns = sum(int(x["stages"]["provider_ns"]) for x in delegated["executions"])
        assert provider_ns > 0 and delegated["stats"]["execution_ms"] * 1_000_000 + 1_000 >= provider_ns, (form, delegated)


if __name__ == "__main__":
    main()
