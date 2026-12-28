"""Exercise monitored refusals, cached plans, nested accounting and cancellation."""

import argparse
import json
import os
import struct
import time
from pathlib import Path

from tests.phase7.select_carrier.protocol import (assert_error, batch, checked, connect, data_rows,
                                                  message, one_value, query, send, sql)
from tests.phase7.select_carrier.qualified_timings import configure, evidence, observation, read
from tools.phase7.qib06 import run
from tests.phase7.pgss_probe.observe import result_identity, stats


REFERENCE_SQL = run.ANALYTIC.format(amount=run.AMOUNT + "::numeric") + str(run.SMOKE_THRESHOLD)


def native_receipt(wire):
    stages = observation(wire)
    witness = evidence(wire)
    assert witness.get("engine") == "postgresql" and int(witness.get("provider_scans", 0)) == 0, witness
    assert int(witness.get("proposals", 0)) == 0, witness
    assert stages["provider_ns"] == "na", stages
    return witness


def direct_refusals(socket, track, planning):
    cases = [
        "SET pg_stat_statements.track = 'none'",
        "SET pg_stat_statements.track = '" + ("all" if track == "top" else "top") + "'",
        "SET pg_stat_statements.track_planning = " + ("off" if planning else "on"),
        "SET pg_stat_statements.track_utility = off",
        "SET compute_query_id = off",
        "SET compute_query_id = auto",
    ]
    results = {}
    for setting in cases:
        with connect(socket, timeout=120) as wire:
            configure(wire, "off", True)
            baseline = result_identity(read(wire, "analytic_literal"))
            query(wire, "SET pg_qi.routing_mode=qualified")
            query(wire, setting)
            actual = result_identity(read(wire, "analytic_literal"))
            assert actual == baseline, (setting, actual, baseline)
            results[setting] = native_receipt(wire)
    return results


def parse_named(wire):
    statement, oids = run.QUERIES["analytic_bind"]
    return checked(send(wire, message(b"P", b"pq79_named\0" + statement.encode() + b"\0" +
                        struct.pack("!HII", len(oids), *oids)), message(b"S")), b"T")


def bind_named(wire, portal):
    amount = run.AMOUNT.encode()
    payload = (portal + b"\0pq79_named\0" + struct.pack("!HHHHIqI", 2, 1, 0, 2, 8,
                    run.SMOKE_THRESHOLD, len(amount)) + amount + struct.pack("!H", 0))
    return checked(send(wire, message(b"B", payload), message(b"S")), b"T")


def exec_named(wire, portal, count=0):
    return checked(send(wire, message(b"E", portal + b"\0" + struct.pack("!I", count)), message(b"S")), b"T")


def close_named(wire, portal):
    return checked(send(wire, message(b"C", b"P" + portal + b"\0"), message(b"S")), b"T")


def profile_drift(socket, planning, library):
    changed = "off" if planning else "on"
    initial = "on" if planning else "off"
    actual = {}
    with connect(socket, timeout=120) as wire:
        configure(wire, "off", True)
        reference = data_rows(query(wire, REFERENCE_SQL))
        query(wire, "SET pg_qi.routing_mode=qualified")
        query(wire, "BEGIN READ ONLY")
        parse_named(wire)
        bind_named(wire, b"drift")
        query(wire, "SET LOCAL pg_stat_statements.track_planning=" + changed)
        assert data_rows(exec_named(wire, b"drift")) == reference
        actual["changed_before_execute"] = native_receipt(wire)
        close_named(wire, b"drift")
        query(wire, "SET LOCAL pg_stat_statements.track_planning=" + initial)
        query(wire, "SET LOCAL plan_cache_mode=force_generic_plan")
        bind_named(wire, b"original_generic")
        close_named(wire, b"original_generic")
        query(wire, "SET LOCAL pg_stat_statements.track_planning=" + changed)
        bind_named(wire, b"late_restore")
        query(wire, "SET LOCAL pg_stat_statements.track_planning=" + initial)
        assert data_rows(exec_named(wire, b"late_restore")) == reference
        actual["changed_at_bind_restored_before_execute"] = native_receipt(wire)
        close_named(wire, b"late_restore")
        query(wire, "COMMIT")

        if library is not None:
            query(wire, "SET plan_cache_mode=force_custom_plan")
            query(wire, "BEGIN READ ONLY")
            bind_named(wire, b"late_hook")
            assert "'" not in library, library
            query(wire, f"LOAD '{library}'")
            assert data_rows(exec_named(wire, b"late_hook")) == reference
            actual["late_hook_after_bind"] = native_receipt(wire)
            close_named(wire, b"late_hook")
            query(wire, "COMMIT")
        assert one_value(wire, "SHOW qi_select_test.capacity") == b"free"
    return actual


def nested(socket, track):
    results = {}
    for mode in ("off", "qualified"):
        with connect(socket, timeout=120) as wire:
            query(wire, "CREATE OR REPLACE FUNCTION pq79_nested() RETURNS bigint LANGUAGE plpgsql AS $$ "
                        "DECLARE n bigint; BEGIN SELECT count(DISTINCT aa) INTO n FROM comparison_heap "
                        "WHERE id >= 580001; RETURN n; END $$")
            one_value(wire, "SELECT pg_stat_statements_reset()")
            configure(wire, mode, True)
            query(wire, "SET client_min_messages=debug1")
            replies = query(wire, "SELECT pq79_nested()")
            (value,), = data_rows(replies)
            traces = [body for kind, body in replies if kind == b"N" and
                      b"pg_qi nested SELECT engine=" in body]
            if mode == "qualified":
                assert traces and all(b"engine=postgresql" in t and b"scans=0" in t for t in traces), traces
                if track == "top":
                    assert all(b"proposals=0" in t for t in traces), traces
            nested_rows = data_rows(query(wire, "SELECT queryid,calls FROM pg_stat_statements "
                                               "WHERE NOT toplevel AND query LIKE 'SELECT count(DISTINCT aa)%' "
                                               "AND query LIKE '%comparison_heap%'"))
            rows = [(int(qid), int(calls)) for qid, calls in nested_rows]
            if track == "top":
                assert not rows, rows
            else:
                assert len(rows) == 1 and rows[0][0] != 0 and rows[0][1] == 1, rows
            results[mode] = {"value": value.decode(), "nested_entries": rows}
            if mode == "qualified":
                results[mode]["trace"] = [next((field[1:].decode(errors="replace") for field in t.split(b"\0") if field.startswith(b"M")), "") for t in traces]
    assert results["off"] == {k: v for k, v in results["qualified"].items() if k != "trace"}, results
    return results


def rollback_profile(socket, track):
    with connect(socket, timeout=120) as wire:
        configure(wire, "off", True)
        reference = result_identity(read(wire, "analytic_literal"))
        assert reference["transaction"] == "I", reference
        query(wire, "SET pg_qi.routing_mode=qualified")
        query(wire, "BEGIN READ ONLY")
        query(wire, "SET LOCAL pg_stat_statements.track=none")
        assert result_identity(read(wire, "analytic_literal")) == {**reference, "transaction": "T"}
        refusal = native_receipt(wire)
        query(wire, "ROLLBACK")
        assert one_value(wire, "SHOW pg_stat_statements.track").decode() == track
        assert result_identity(read(wire, "analytic_literal")) == reference
        restored = evidence(wire)
        assert restored.get("engine") == "duckdb" and int(restored["provider_scans"]) > 0, restored
        return {"changed": refusal, "restored": restored}


def reload_save(socket):
    # The fixture sets save in postgresql.conf, so ALTER SYSTEM and SIGHUP
    # can change its effective value. Keep the same backend across both reloads.
    with connect(socket, timeout=120) as wire:
        configure(wire, "off", True)
        reference = result_identity(read(wire, "analytic_literal"))
        query(wire, "SET pg_qi.routing_mode=qualified")

        def reload(expected, statement):
            query(wire, "SET default_transaction_read_only=off")
            query(wire, statement)
            assert one_value(wire, "SELECT pg_reload_conf()") == b"t"
            deadline = time.monotonic() + 10
            while one_value(wire, "SHOW pg_stat_statements.save").decode() != expected:
                assert time.monotonic() < deadline, "PGSS save did not reload"
                time.sleep(.02)
            query(wire, "SET default_transaction_read_only=on")

        try:
            reload("off", "ALTER SYSTEM SET pg_stat_statements.save=off")
            assert result_identity(read(wire, "analytic_literal")) == reference
            refusal = native_receipt(wire)
        finally:
            reload("on", "ALTER SYSTEM RESET pg_stat_statements.save")
        assert result_identity(read(wire, "analytic_literal")) == reference
        restored = evidence(wire)
        assert restored.get("engine") == "duckdb" and int(restored["provider_scans"]) > 0, restored
        return {"reloaded_off": refusal, "reloaded_on": restored}


def untracked_cursor(socket):
    with connect(socket, timeout=120) as wire:
        configure(wire, "off", True)
        reference = data_rows(query(wire, REFERENCE_SQL))
        query(wire, "SET pg_qi.routing_mode=qualified")
        query(wire, "BEGIN READ ONLY")
        query(wire, "DECLARE pq79_gate NO SCROLL CURSOR FOR " + REFERENCE_SQL)
        assert data_rows(query(wire, "FETCH 1 FROM pq79_gate")) == reference
        refusal = native_receipt(wire)
        assert refusal["reason"] == "capture" and refusal["invocation"] == "cursor", refusal
        query(wire, "CLOSE pq79_gate")
        query(wire, "COMMIT")
        assert one_value(wire, "SHOW qi_select_test.capacity") == b"free"
    return refusal


def cancel(socket):
    with connect(socket, timeout=120) as wire:
        one_value(wire, "SELECT pg_stat_statements_reset()")
        configure(wire, "qualified", True)
        query(wire, "SET statement_timeout='10ms'")
        assert_error(send(wire, sql("SELECT pg_sleep(0.2) AS pq79_cancel")), b"57014")
        query(wire, "SET statement_timeout=0")
        calls = int(one_value(wire, "SELECT coalesce(sum(calls),0) FROM pg_stat_statements "
                                    "WHERE toplevel AND query LIKE 'SELECT pg_sleep(%) AS pq79_cancel'"))
        assert calls == 0, calls
        assert one_value(wire, "SELECT 1") == b"1"
        assert one_value(wire, "SHOW qi_select_test.capacity") == b"free"
    return {"sqlstate": "57014", "completed_calls": calls, "recovered": True}


def cancel_provider(socket, server_log):
    with connect(socket, timeout=120) as wire, server_log.open("rb") as log:
        one_value(wire, "SELECT pg_stat_statements_reset()")
        configure(wire, "off", True)
        reference = result_identity(read(wire, "analytic_literal"))
        # Remove the native reference's calls before inducing the failure.
        one_value(wire, "SELECT pg_stat_statements_reset()")
        query(wire, "SET pg_qi.routing_mode=qualified")
        query(wire, "SET duckdb.log_pg_explain=on")
        query(wire, "SET log_min_messages=notice")
        pid = int(one_value(wire, "SELECT pg_backend_pid()"))
        query(wire, "BEGIN READ ONLY")
        log.seek(0, os.SEEK_END)
        wire.write(sql(REFERENCE_SQL))
        wire.flush()
        # Establish the observer only after the actual provider scan begins:
        # adding it before the vote would change the calibrated connection count.
        prefix = f"[{pid}]".encode()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if any(prefix in line and b"(PGDuckDB/PostgresTableReader)" in line for line in log.readlines()):
                break
            time.sleep(.002)
        else:
            raise AssertionError("no provider scan before cancellation")
        with connect(socket, timeout=120) as observer:
            assert one_value(observer, f"SELECT state='active' AND query LIKE 'SELECT count(DISTINCT aa),%' "
                                        f"FROM pg_stat_activity WHERE pid={pid}") == b"t"
            assert one_value(observer, f"SELECT pg_cancel_backend({pid})") == b"t"
            assert_error(batch(wire), b"57014", b"E")
        query(wire, "ROLLBACK")
        receipt = evidence(wire)
        assert receipt["sqlstate"] == "57014" and receipt["provider"] == "pg_duckdb", receipt
        calls = int(one_value(wire, "SELECT coalesce(sum(calls),0) FROM pg_stat_statements WHERE toplevel "
                                    "AND query LIKE 'SELECT count(DISTINCT aa),%' AND query LIKE '%comparison_heap%'"))
        assert calls == 0, calls
        deadline = time.monotonic() + 5
        while one_value(wire, "SHOW qi_select_test.connections") != b"1":
            assert time.monotonic() < deadline, "cancellation observer did not disconnect"
            time.sleep(.01)
        assert one_value(wire, "SHOW qi_select_test.capacity") == b"free"
        query(wire, "SET duckdb.log_pg_explain=off")
        assert result_identity(read(wire, "analytic_literal")) == reference
        recovered = evidence(wire)
        assert recovered.get("engine") == "duckdb" and int(recovered["provider_scans"]) > 0, recovered
        return {"actual_scan_seen": True, "sqlstate": "57014", "completed_calls": calls,
                "cancelled_receipt": receipt, "recovered_receipt": recovered}


def generic_native(socket, planning):
    results = {}
    for mode in ("off", "qualified"):
        with connect(socket, timeout=120) as wire:
            one_value(wire, "SELECT pg_stat_statements_reset()")
            configure(wire, mode, True)
            query(wire, "SET plan_cache_mode=force_generic_plan")
            query(wire, "BEGIN READ ONLY")
            parse_named(wire)
            for i in range(3):
                bind_named(wire, b"")
                actual = exec_named(wire, b"")
                assert len(data_rows(actual)) == 1, actual
                if mode == "qualified":
                    native_receipt(wire)
                close_named(wire, b"")
            query(wire, "COMMIT")
            counters = stats(wire)
            assert counters["queryid"] != 0 and counters["calls"] == counters["rows"] == 3, counters
            assert counters["plans"] == (1 if planning else 0), counters
            results[mode] = {"queryid": counters["queryid"], "rows": [v.decode() for v in data_rows(actual)[0]],
                             "calls": counters["calls"], "plans": counters["plans"]}
    assert results["off"] == results["qualified"], results
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("socket", type=Path)
    parser.add_argument("--track", choices=("top", "all"), default="top")
    parser.add_argument("--planning", action="store_true")
    parser.add_argument("--unknown-library")
    parser.add_argument("--fitted", action="store_true")
    parser.add_argument("--server-log", type=Path)
    parser.add_argument("--reload-save", action="store_true")
    args = parser.parse_args()
    actual = {"refusals": direct_refusals(args.socket, args.track, args.planning),
              "profile_drift": profile_drift(args.socket, args.planning, args.unknown_library),
              "nested": nested(args.socket, args.track), "cancel": cancel(args.socket),
              "rollback_profile": rollback_profile(args.socket, args.track)}
    if args.track == "top":
        actual["untracked_cursor"] = untracked_cursor(args.socket)
    if args.server_log is not None:
        actual["cancel_provider"] = cancel_provider(args.socket, args.server_log)
    if args.reload_save:
        actual["reload_save"] = reload_save(args.socket)
    if args.fitted:
        actual["generic_native"] = generic_native(args.socket, args.planning)
    print(json.dumps(actual, indent=2, sort_keys=True), flush=True)


if __name__ == "__main__":
    main()
