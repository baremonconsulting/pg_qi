"""Functional stage observation checks on an independently calibrated site."""

import concurrent.futures
import struct
import sys
import time
from pathlib import Path

from tools.phase7.qib06 import report, run
from tools.phase7.select_site.measurement_plan import measured_work_mem, with_work_mem
from tests.phase7.select_carrier.protocol import batch, checked, connect, data_rows, message, one_value, query, send, sql


def observation(wire):
    raw = one_value(wire, "SHOW pg_qi.select_stage_timings").decode()
    fields = report.receipt_fields(raw)
    assert fields["version"] == "1", raw
    assert int(fields["run_ns"]) > 0, raw
    return fields


def configure(wire, mode, enabled, work_mem_kb=None):
    if work_mem_kb is None:
        work_mem_kb = measured_work_mem()
    for setting in with_work_mem(run.SETTINGS, work_mem_kb):
        query(wire, "SET " + setting)
    query(wire, f"SET pg_qi.routing_mode={mode}")
    query(wire, "SET duckdb.force_execution=off")
    query(wire, f"SET pg_qi.measure_select_stages={'on' if enabled else 'off'}")


def read(wire, kind):
    if kind == "analytic_bind":
        statement, oids = run.QUERIES["analytic_bind"]
        details = struct.pack("!HII", len(oids), *oids)
        checked(send(wire, message(b"P", b"analytic_bind\0" + statement.encode() + b"\0" + details),
                     message(b"S")), b"I")
    return run.perform(wire, [kind, run.SMOKE_THRESHOLD])


def evidence(wire):
    return report.receipt_fields(one_value(wire, "SHOW pg_qi.qualified_evidence").decode())


def check_bound_portals(wire):
    query(wire, "SET plan_cache_mode=force_generic_plan")
    query(wire, "BEGIN")
    sync = message(b"S")
    parse = message(b"P", b"timed_generic\0SELECT $1::bigint\0" + struct.pack("!HI", 1, 20))
    binds = []
    for name, value in ((b"first", 7), (b"reused", 8)):
        payload = struct.pack("!HHHIqH", 1, 1, 1, 8, value, 0)
        binds.append(message(b"B", name + b"\0timed_generic\0" + payload))
    prepared = checked(send(wire, parse, *binds, sync), b"T")
    assert [kind for kind, _ in prepared] == [b"1", b"2", b"2", b"Z"], prepared
    # Execute in the opposite order to Bind. Each portal owns its sample.
    for name, value in ((b"reused", b"8"), (b"first", b"7")):
        execute = message(b"E", name + b"\0" + struct.pack("!I", 0))
        assert data_rows(checked(send(wire, execute, sync), b"T")) == [(value,)]
        staged = observation(wire)
        if name == b"first":
            assert staged["planner_ns"] != "na" and int(staged["planner_ns"]) > 0, staged
        else:
            assert staged["planner_ns"] == "na", staged
    query(wire, "ROLLBACK")


def check_cancel(socket):
    with connect(socket) as wire, connect(socket) as observer:
        configure(wire, "off", True)
        pid = int(one_value(wire, "SELECT pg_backend_pid()"))
        statement = "SELECT pg_sleep(5)"
        wire.write(sql(statement))
        wire.flush()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            response = executor.submit(batch, wire)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                running = one_value(observer, f"SELECT state = 'active' AND query = '{statement}' "
                                               f"FROM pg_stat_activity WHERE pid = {pid}")
                if running == b"t":
                    break
                time.sleep(.005)
            else:
                raise AssertionError("timed cancellation target never became active")
            assert one_value(observer, f"SELECT pg_cancel_backend({pid})") == b"t"
            assert any(kind == b"E" and b"C57014\0" in body for kind, body in response.result(timeout=3))
        stages = observation(wire)
        assert stages["sqlstate"] == "57014" and stages["first_row_ns"] == "na", stages
        assert one_value(wire, "SELECT 1") == b"1"


def main(socket, require_qualified):
    with connect(socket, timeout=120) as wire:
        assert one_value(wire, "SHOW pg_qi.measure_select_stages") == b"off"
        assert one_value(wire, "SHOW pg_qi.select_stage_timings") == b"none"
        configure(wire, "off", True)
        native = read(wire, "analytic_literal")
        observed = observation(wire)
        assert int(observed["planner_ns"]) > 0
        assert 0 < int(observed["first_row_ns"]) <= int(observed["run_ns"])
        assert int(observed["delivery_ns"]) > 0 and observed["provider_ns"] == "na"
        assert observed["receipt_sequence"] == "0", observed
        assert read(wire, "analytic_bind")["rows_sha256"] == native["rows_sha256"]
        bound = observation(wire)
        assert bound["planner_ns"] != "na" and int(bound["planner_ns"]) > 0, bound
        check_bound_portals(wire)

    kinds = ("analytic_literal", "analytic_bind") if require_qualified else ()
    for kind in kinds:
        results = []
        for enabled in (False, True):
            with connect(socket, timeout=120) as wire:
                configure(wire, "qualified", enabled)
                plan_id = int(one_value(wire, "SHOW pg_qi.qualified_plan_id"))
                result = read(wire, kind)
                selected = evidence(wire)
                assert int(one_value(wire, "SHOW pg_qi.qualified_plan_id")) == plan_id + 1
                assert selected.get("engine") == "duckdb" and int(selected["provider_scans"]) > 0, selected
                assert selected["eligible"] == selected["safe"] == selected["beneficial"] == "pass"
                if enabled:
                    stages = observation(wire)
                    assert stages["receipt_sequence"] == selected["sequence"]
                    assert all(stages[field] != "na" and int(stages[field]) > 0 for field in (
                        "planner_ns", "qualification_ns", "provider_ns", "transport_ns", "delivery_ns")), stages
                    # Here materialisation must include executing the aggregate,
                    # not only scheduling its work in DuckDB's Submit.
                    assert 10_000_000 < int(stages["materialise_ns"]) <= int(stages["provider_ns"]), stages
                    assert 0 < int(stages["first_row_ns"]) <= int(stages["run_ns"]), stages
                else:
                    assert one_value(wire, "SHOW pg_qi.select_stage_timings") == b"none"
                results.append({k: result[k] for k in ("types", "row_count", "rows_sha256", "sqlstate", "transaction")})
        assert results[0] == results[1]
        assert results[0]["rows_sha256"] == native["rows_sha256"]

    with connect(socket, timeout=120) as wire:
        configure(wire, "shadow", True)
        assert read(wire, "analytic_literal")["rows_sha256"] == native["rows_sha256"]
        assert observation(wire)["provider_ns"] == "na"
        replies = send(wire, sql("SELECT 1 / (id - id) FROM comparison_heap WHERE id = 580001"))
        assert any(kind == b"E" and b"C22012\0" in body for kind, body in replies)
        assert observation(wire)["sqlstate"] == "22012"
        assert one_value(wire, "SELECT 1") == b"1"
        query(wire, "SET plan_cache_mode=force_generic_plan")
        query(wire, "PREPARE timing_generic(bigint) AS SELECT $1")
        assert one_value(wire, "EXECUTE timing_generic(7)") == b"7"
        assert one_value(wire, "EXECUTE timing_generic(8)") == b"8"
        assert observation(wire)["planner_ns"] == "na"
        configure(wire, "off", False)
        assert one_value(wire, "SHOW pg_qi.select_stage_timings") == b"none"
    check_cancel(socket)
    print("Native, shadow and optional qualified stage observation, SQLSTATE and parity verified")


if __name__ == "__main__":
    main(Path(sys.argv[1]), "--qualified" in sys.argv[2:])
