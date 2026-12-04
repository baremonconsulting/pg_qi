#!/usr/bin/env python3
"""Exercise qualified routing on the calibrated private site fixture."""

import struct
import sys
import time
from contextlib import ExitStack

from protocol import assert_error, checked, connect, data_rows, message, one_value, query, send, typed_read


COUNTS = b", ".join(f"count(DISTINCT a{letter})".encode() for letter in "abcdefg")
SUBJECT = b"SELECT " + COUNTS + b", $2 AS amount FROM comparison_heap WHERE id >= $1"
AMOUNT = b"0.99999999999999999999999999999999999999"
THRESHOLD = struct.pack("!q", 580001)
INPUT = [(20, 1, THRESHOLD), (1700, 0, AMOUNT)]


def receipt(wire):
    return one_value(wire, "SHOW pg_qi.qualified_evidence")


def expect_failure(wire, sqlstate, stage=b"run", reason=None, provider=None):
    evidence = receipt(wire)
    marker, *items = evidence.split(b";")
    assert marker == b"failed", evidence
    fields = dict(item.split(b"=", 1) for item in items)
    assert (fields[b"stage"], fields[b"sqlstate"]) == (stage, sqlstate), fields
    assert reason is None or fields[b"reason"] == reason, fields
    assert provider is None or fields[b"provider"] == provider, fields


def expect_engine(wire, before, engine, reason="selected"):
    evidence = receipt(wire)
    assert evidence != before and evidence.startswith(b"sequence="), evidence
    facts = dict(item.split(b"=", 1) for item in evidence.split(b";"))
    assert facts[b"engine"] == engine.encode(), evidence
    if reason is not None:
        assert facts[b"reason"] == reason.encode(), evidence
    if engine == "duckdb":
        assert all(facts[key] == b"pass" for key in (b"eligible", b"safe", b"beneficial")), evidence
        assert facts[b"provider_scans"] == b"1", evidence
    else:
        assert facts[b"eligible"] == facts[b"safe"] == b"unknown", evidence
        assert facts[b"beneficial"] == b"not_evaluated" and facts[b"provider_scans"] == b"0", evidence


def bind_named(portal):
    return message(b"B", portal + b"\0overlap\0" + struct.pack("!HHHHIqI", 2, 1, 0, 2, 8,
                                                                  580001, len(AMOUNT)) +
                   AMOUNT + struct.pack("!HH", 1, 1))


def execute_named(portal, count):
    return message(b"E", portal + b"\0" + struct.pack("!I", count))


def check_reservation(wire, reference):
    sync = message(b"S")
    parse = message(b"P", b"overlap\0" + SUBJECT + b"\0" + struct.pack("!HII", 2, 20, 1700))
    query(wire, "BEGIN READ ONLY")
    bound = checked(send(wire, parse, bind_named(b"first"), message(b"D", b"Pfirst\0"), sync), b"T")
    assert [kind for kind, _ in bound] == [b"1", b"2", b"T", b"Z"], bound
    before = receipt(wire)
    assert before == b"pending", before
    first = checked(send(wire, execute_named(b"first", 1), sync), b"T")
    assert [kind for kind, _ in first] == [b"D", b"s", b"Z"], first
    assert data_rows(first) == reference
    expect_engine(wire, before, "duckdb")

    before = receipt(wire)
    overlap = checked(send(wire, bind_named(b"second"), execute_named(b"second", 0), sync), b"T")
    assert data_rows(overlap) == reference
    expect_engine(wire, before, "postgresql", "capacity")
    checked(send(wire, message(b"C", b"Pfirst\0"), sync), b"T")

    before = receipt(wire)
    reuse = checked(send(wire, bind_named(b"third"), execute_named(b"third", 0), sync), b"T")
    assert data_rows(reuse) == reference
    expect_engine(wire, before, "duckdb")
    before = receipt(wire)
    after_exhaustion = checked(send(wire, bind_named(b"fourth"), execute_named(b"fourth", 0), sync), b"T")
    assert data_rows(after_exhaustion) == reference
    expect_engine(wire, before, "duckdb")
    query(wire, "COMMIT")


def check_stop(wire, reference):
    sync = message(b"S")
    simple = "SELECT count(*) FROM cap_left WHERE k = 2"
    prepared = "EXECUTE stop_statement(2)"
    original_cache_mode = one_value(wire, "SHOW plan_cache_mode").decode()
    query(wire, "SET duckdb.force_execution=off")
    query(wire, "SET plan_cache_mode=force_generic_plan")
    query(wire, "PREPARE stop_statement(int) AS SELECT count(*) FROM cap_left WHERE k = $1")
    for statement in (simple, prepared):
        before = receipt(wire)
        assert data_rows(query(wire, statement)) == [(b"1",)]
        expect_engine(wire, before, "duckdb")
    query(wire, "SET plan_cache_mode=" + original_cache_mode)

    query(wire, "BEGIN READ ONLY")
    before = receipt(wire)
    held = checked(send(wire, bind_named(b"stop_held"), execute_named(b"stop_held", 1), sync), b"T")
    assert data_rows(held) == reference and [kind for kind, _ in held] == [b"2", b"D", b"s", b"Z"], held
    expect_engine(wire, before, "duckdb")
    query(wire, "SET LOCAL pg_qi.routing_mode=off")
    assert one_value(wire, "SHOW pg_qi.routing_mode") == b"off"
    closed = checked(send(wire, message(b"C", b"Pstop_held\0"), sync), b"T")
    assert [kind for kind, _ in closed] == [b"3", b"Z"], closed

    query(wire, "SET LOCAL plan_cache_mode=force_generic_plan")
    for statement in (simple, prepared):
        rows = data_rows(query(wire, "EXPLAIN (ANALYZE, COSTS OFF, TIMING OFF, SUMMARY OFF) " + statement))
        plan = b"\n".join(row[0] for row in rows)
        assert b"Scan" in plan and b"cap_left" in plan and b"actual rows=" in plan, plan
        assert b"Custom Scan" not in plan and b"DuckDB" not in plan, plan
        assert data_rows(query(wire, statement)) == [(b"1",)]
    query(wire, "COMMIT")
    query(wire, "DEALLOCATE stop_statement")
    before = receipt(wire)
    resumed = checked(typed_read(wire, SUBJECT, INPUT, 1), b"I")
    assert data_rows(resumed) == reference, resumed
    expect_engine(wire, before, "duckdb")
    print("STOP closed an accepted portal, ran new simple and prepared reads natively and released capacity")


def check_savepoint_release(wire, reference):
    sync = message(b"S")
    query(wire, "BEGIN READ ONLY")
    before = receipt(wire)
    first = checked(send(wire, bind_named(b"kept"), execute_named(b"kept", 1), sync), b"T")
    assert [kind for kind, _ in first] == [b"2", b"D", b"s", b"Z"], first
    assert data_rows(first) == reference
    expect_engine(wire, before, "duckdb")
    query(wire, "SAVEPOINT restore_capacity")
    query(wire, "SET LOCAL qi_select_test.fail_run=on")
    assert_error(send(wire, execute_named(b"kept", 0), sync), b"XX001", b"E")
    query(wire, "ROLLBACK TO SAVEPOINT restore_capacity")
    expect_failure(wire, b"XX001", reason=b"selected", provider=b"pg_duckdb")
    query(wire, "RELEASE SAVEPOINT restore_capacity")
    before = receipt(wire)
    recovered = checked(send(wire, bind_named(b"recovered"), execute_named(b"recovered", 0), sync), b"T")
    assert data_rows(recovered) == reference
    expect_engine(wire, before, "duckdb")
    query(wire, "COMMIT")
    # A failing trace of the run failure leaves the provider cursor and the lease released too.
    query(wire, "SET log_min_messages=debug1")
    query(wire, "SET qi_select_test.fail_run_audit=on")
    query(wire, "BEGIN READ ONLY")
    checked(send(wire, bind_named(b"audited"), execute_named(b"audited", 1), sync), b"T")
    query(wire, "SAVEPOINT audit_capacity")
    query(wire, "SET LOCAL qi_select_test.fail_run=on")
    assert_error(send(wire, execute_named(b"audited", 0), sync), b"XX001", b"E")
    query(wire, "ROLLBACK TO SAVEPOINT audit_capacity")
    expect_failure(wire, b"XX001", reason=b"selected", provider=b"pg_duckdb")
    assert one_value(wire, "SHOW qi_select_test.run_audit_fault_seen") == b"on"
    query(wire, "RELEASE SAVEPOINT audit_capacity")
    before = receipt(wire)
    recovered = checked(send(wire, bind_named(b"after_audit"), execute_named(b"after_audit", 0), sync), b"T")
    assert data_rows(recovered) == reference
    expect_engine(wire, before, "duckdb")
    query(wire, "COMMIT")
    query(wire, "SET qi_select_test.fail_run_audit=off")
    query(wire, "RESET log_min_messages")


def check_shared_reservation(wire, socket_dir, reference):
    sync = message(b"S")
    query(wire, "BEGIN READ ONLY")
    query(wire, "SET LOCAL qi_select_test.shared_capacity=on")
    before = receipt(wire)
    first = checked(send(wire, bind_named(b"capacity"), execute_named(b"capacity", 1), sync), b"T")
    assert data_rows(first) == reference
    expect_engine(wire, before, "duckdb")

    with connect(socket_dir) as concurrent:
        for setting in ("default_transaction_read_only=on", "work_mem='4MB'",
                        "pg_qi.routing_mode=qualified", "qi_select_test.shared_capacity=on"):
            query(concurrent, "SET " + setting)
        before = receipt(concurrent)
        assert data_rows(checked(typed_read(concurrent, SUBJECT, INPUT, 1), b"I")) == reference
        expect_engine(concurrent, before, "postgresql", "capacity")

        checked(send(wire, message(b"C", b"Pcapacity\0"), sync), b"T")
        before = receipt(concurrent)
        assert data_rows(checked(typed_read(concurrent, SUBJECT, INPUT, 1), b"I")) == reference
        expect_engine(concurrent, before, "duckdb")
    query(wire, "COMMIT")


def check_shared_release(wire, socket_dir, reference):
    """A reservation that holds the cluster-wide slot frees it for another backend after a refusal, an error, a
    cancellation and the end of a transaction that still has its portal open (PQ-88)."""
    sync = message(b"S")

    def read(session, engine, reason, scans):
        before = receipt(session)
        replies = checked(typed_read(session, SUBJECT, INPUT, 1), b"I")
        assert data_rows(replies) == reference, replies
        evidence = receipt(session)
        assert evidence != before and evidence.startswith(b"sequence="), evidence
        facts = dict(item.split(b"=", 1) for item in evidence.split(b";"))
        assert (facts[b"engine"], facts[b"reason"], facts[b"provider_scans"]) == (engine, reason, scans), evidence

    def failed(fault, sqlstate):
        query(wire, f"SET qi_select_test.{fault}=on")
        assert_error(typed_read(wire, SUBJECT, INPUT, 1), sqlstate)
        expect_failure(wire, sqlstate, reason=b"selected", provider=b"pg_duckdb")
        query(wire, f"SET qi_select_test.{fault}=off")

    query(wire, "SET qi_select_test.shared_capacity=on")
    with ExitStack() as stack:
        # The server allows two connections, and the backend of check_shared_reservation's session may still hold
        # its slot while it exits.
        for _ in range(500):
            try:
                other = stack.enter_context(connect(socket_dir))
                break
            except EOFError:
                time.sleep(0.01)
        else:
            raise RuntimeError("no connection slot became free")
        for setting in ("default_transaction_read_only=on", "work_mem='4MB'",
                        "pg_qi.routing_mode=qualified", "qi_select_test.shared_capacity=on"):
            query(other, "SET " + setting)
        # The provider declines the grant. PostgreSQL runs the read in a portal that stays suspended, and the slot is
        # free for the other backend before that portal ends.
        query(wire, "SET qi_select_test.resource_veto=on")
        query(wire, "BEGIN READ ONLY")
        before = receipt(wire)
        declined = checked(send(wire, bind_named(b"declined"), execute_named(b"declined", 1), sync), b"T")
        assert data_rows(declined) == reference and [kind for kind, _ in declined] == [b"2", b"D", b"s", b"Z"], declined
        facts = dict(item.split(b"=", 1) for item in receipt(wire).split(b";"))
        assert receipt(wire) != before and (facts[b"engine"], facts[b"reason"], facts[b"provider_scans"]) == (
            b"postgresql", b"resource", b"0"), facts
        read(other, b"duckdb", b"selected", b"1")
        query(wire, "COMMIT")
        query(wire, "SET qi_select_test.resource_veto=off")
        # The delegated run fails, and a cancellation stops the provider's scan.
        failed("fail_run", b"XX001")
        read(other, b"duckdb", b"selected", b"1")
        failed("cancel_scan", b"57014")
        read(other, b"duckdb", b"selected", b"1")
        # A suspended portal keeps the slot until its transaction ends, without a Close.
        for end in ("COMMIT", "ROLLBACK"):
            query(wire, "BEGIN READ ONLY")
            before = receipt(wire)
            held = checked(send(wire, bind_named(b"held"), execute_named(b"held", 1), sync), b"T")
            assert data_rows(held) == reference and [kind for kind, _ in held] == [b"2", b"D", b"s", b"Z"], held
            expect_engine(wire, before, "duckdb")
            read(other, b"postgresql", b"capacity", b"0")
            query(wire, end)
            read(other, b"duckdb", b"selected", b"1")
    query(wire, "SET qi_select_test.shared_capacity=off")
    print("The shared slot was free for another backend after a refusal, an error, a cancellation, COMMIT and"
          " ROLLBACK with an open portal")


def check_positioned_update(wire):
    query(wire, "SET default_transaction_read_only=off")
    query(wire, "BEGIN READ WRITE")
    before = receipt(wire)
    parse = message(b"P", b"updatable\0SELECT id FROM comparison_heap WHERE id = 580001\0\0\0")
    bind = message(b"B", b"update_cursor\0updatable\0\0\0\0\0\0\0")
    result = checked(send(wire, parse, bind, execute_named(b"update_cursor", 1), message(b"S")), b"T")
    assert data_rows(result) == [(b"580001",)], result
    expect_engine(wire, before, "postgresql", None)
    update = query(wire, "UPDATE comparison_heap SET aa = aa WHERE CURRENT OF update_cursor")
    assert (b"C", b"UPDATE 1\0") in update, update
    query(wire, "ROLLBACK")
    query(wire, "CREATE ROLE carrier_other_receipt SUPERUSER")
    query(wire, 'SET "Role" TO carrier_other_receipt')
    assert receipt(wire) == b"none"
    query(wire, "SELECT 1")
    expect_engine(wire, b"none", "postgresql", None)
    query(wire, "RESET ROLE")
    assert receipt(wire) == b"none"
    query(wire, "DROP ROLE carrier_other_receipt")
    before = receipt(wire)
    query(wire, "SELECT 1")
    expect_engine(wire, before, "postgresql", None)
    query(wire, "DISCARD ALL")
    assert receipt(wire) == b"none"


if __name__ == "__main__":
    with connect(sys.argv[1]) as wire:
        for setting in ("work_mem='4MB'", "jit=off", "enable_presorted_aggregate=off",
                        "max_parallel_workers_per_gather=0", "plan_cache_mode=force_custom_plan",
                        "default_transaction_read_only=on"):
            query(wire, "SET " + setting)
        query(wire, "SET duckdb.force_execution=on")
        query(wire, "SELECT count(*) FROM comparison_heap")
        query(wire, "SET duckdb.force_execution=off")
        query(wire, "SET pg_qi.routing_mode=off")
        native = checked(typed_read(wire, SUBJECT, INPUT, 1), b"I")
        binary_amount = data_rows(native)[0][-1]
        query(wire, "SET pg_qi.routing_mode=qualified")
        before = receipt(wire)
        selected = checked(typed_read(wire, SUBJECT, [(20, 1, THRESHOLD), (1700, 1, binary_amount)], 1),
                           b"I")
        assert selected == native
        expect_engine(wire, before, "duckdb")
        query(wire, "SET log_min_messages=debug1")
        query(wire, "SET qi_select_test.fail_start=on")
        assert_error(typed_read(wire, SUBJECT, INPUT, 1), b"XX001")
        expect_failure(wire, b"XX001", b"start", reason=b"executor", provider=b"none")
        query(wire, "SET qi_select_test.fail_start_audit=on")
        assert_error(typed_read(wire, SUBJECT, INPUT, 1), b"XX001")
        expect_failure(wire, b"XX001", b"start", reason=b"executor", provider=b"none")
        assert one_value(wire, "SHOW qi_select_test.start_audit_fault_seen") == b"on"
        query(wire, "SET qi_select_test.fail_start_audit=off")
        query(wire, "SET qi_select_test.fail_start=off")
        query(wire, "RESET log_min_messages")
        query(wire, "SET log_parameter_max_length_on_error=-1")
        query(wire, "SET pg_qi.routing_mode=off")
        query(wire, "SET qi_select_test.fail_native_run=on")
        native_error = typed_read(wire, SUBJECT, INPUT, 1)
        assert_error(native_error, b"XX001")
        query(wire, "SET qi_select_test.fail_native_run=off")
        query(wire, "SET pg_qi.routing_mode=qualified")
        query(wire, "SET qi_select_test.fail_scan=on")
        provider_error = typed_read(wire, SUBJECT, INPUT, 1)
        assert_error(provider_error, b"XX001")
        def application_fields(replies):
            error, = (body for kind, body in replies if kind == b"E")
            return {item[:1]: item[1:] for item in error.rstrip(b"\0").split(b"\0")
                    if item[:1] not in (b"F", b"L", b"R")}
        assert application_fields(provider_error) == application_fields(native_error), (
            native_error, provider_error)
        assert application_fields(native_error)[b"W"].count(b"parameters") == 1, native_error
        query(wire, "RESET log_parameter_max_length_on_error")
        # The materialisation failed inside the approved proposal, after pg_duckdb was selected.
        expect_failure(wire, b"XX001", reason=b"selected", provider=b"pg_duckdb")
        query(wire, "SET qi_select_test.fail_scan=off")
        before = receipt(wire)
        assert checked(typed_read(wire, SUBJECT, INPUT, 1), b"I") == native
        expect_engine(wire, before, "duckdb")
        check_reservation(wire, data_rows(native))
        check_stop(wire, data_rows(native))
        check_savepoint_release(wire, data_rows(native))
        check_shared_reservation(wire, sys.argv[1], data_rows(native))
        check_shared_release(wire, sys.argv[1], data_rows(native))

        too_wide = b"123456789012345678901234567890123456789"
        before = receipt(wire)
        declined = checked(typed_read(wire, SUBJECT, [(20, 1, THRESHOLD), (1700, 0, too_wide)], 0), b"I")
        assert data_rows(declined)[0][-1] == too_wide
        expect_engine(wire, before, "postgresql", "binding")

        query(wire, "SET work_mem='8MB'")
        before = receipt(wire)
        assert checked(typed_read(wire, SUBJECT, INPUT, 1), b"I") == native
        expect_engine(wire, before, "postgresql", "site_scope")
        query(wire, "SET work_mem='4MB'")
        query(wire, "SET plan_cache_mode=force_generic_plan")
        overflow = SUBJECT.replace(b"$2 AS amount", b"$2::smallint AS amount")
        assert_error(typed_read(wire, overflow, [(20, 1, THRESHOLD), (23, 1, struct.pack("!i", 32768))], 0),
                     b"22003")
        expect_failure(wire, b"22003")
        check_positioned_update(wire)
    print("Qualified Bind/Execute, both engine decisions, reservation overlap and release verified")
