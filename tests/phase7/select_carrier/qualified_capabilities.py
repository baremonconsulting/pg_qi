#!/usr/bin/env python3
"""Check the qualified provider decision and native parity on a private site."""

import struct
import sys
import threading
import time
from pathlib import Path

from protocol import (assert_error, batch, checked, connect, data_rows, message, one_value, query, send, sql,
                      typed_read)
from qualified_protocol import execute_named, expect_failure, receipt


def audit(wire, engine, *, reason=None, delivery=None, scans=None, proposals=None,
          invocation=None, protocol=None):
    raw = receipt(wire)
    assert raw.startswith(b"sequence="), raw
    facts = dict(field.split("=", 1) for field in raw.decode().split(";"))
    assert facts["engine"] == engine, facts
    if engine == "duckdb":
        assert all(facts[gate] == "pass" for gate in ("eligible", "safe", "beneficial")), facts
    if reason is not None:
        assert facts["reason"] == reason, facts
    if delivery is not None:
        assert facts["delivery"] == delivery, facts
    if scans is not None:
        assert int(facts["provider_scans"]) == scans, facts
    if proposals is not None:
        assert int(facts["proposals"]) == proposals, facts
    if invocation is not None:
        assert facts["invocation"] == invocation, facts
    if protocol is not None:
        assert facts["protocol"] == protocol, facts


# Positions in the receipt's workload, as in QiBenefitWorkloadAxis.
SPILL_BYTES = 11
NATIVE_STRUCTURE = 17


def threads(wire):
    """Threads in this backend: PostgreSQL's own and any that DuckDB started."""
    return int(one_value(wire, "SELECT count(*) FROM pg_ls_dir('/proc/' || pg_backend_pid() || '/task')"))


def settled_threads(wire, expected):
    # DuckDB joins the threads of a smaller pool after they finish their current wait.
    deadline = time.monotonic() + 10
    while threads(wire) != expected and time.monotonic() < deadline:
        time.sleep(0.1)
    assert threads(wire) == expected, threads(wire)


def warnings(replies):
    return [payload for kind, payload in replies if kind == b"N" and b"\0SWARNING\0" in b"\0" + payload]


def error_fields(replies):
    error, = [payload for kind, payload in replies if kind == b"E"]
    return {field[:1]: field[1:] for field in error.split(b"\0") if field}


def compare(wire, sql, engine="duckdb", **proof):
    query(wire, "SET pg_qi.routing_mode=off")
    native = data_rows(query(wire, sql))
    query(wire, "SET pg_qi.routing_mode=qualified")
    actual = data_rows(query(wire, sql))
    assert actual == native, (sql, native, actual)
    audit(wire, engine, **proof)
    return actual


def prepared(wire):
    name = b"reuse"
    subject = b"SELECT count(*) FROM cap_left WHERE k >= $1"
    parse = message(b"P", name + b"\0" + subject + b"\0" + struct.pack("!HI", 1, 23))
    bind = message(b"B", b"\0" + name + b"\0" + struct.pack("!HHHIiHH", 1, 1, 1, 4, 2, 1, 1))
    execute = execute_named(b"", 0)
    sync = message(b"S")
    query(wire, "SET plan_cache_mode=force_generic_plan")
    query(wire, "SET qi_select_test.stale_build=on")
    result = checked(send(wire, parse, bind, execute, sync), b"I")
    reference = data_rows(result)
    assert reference == [(struct.pack("!q", 4),)], reference
    audit(wire, "postgresql", reason="calibration", scans=0)
    query(wire, "SET qi_select_test.stale_build=off")
    for mode in ("force_generic_plan", "force_custom_plan"):
        query(wire, "SET plan_cache_mode=" + mode)
        assert data_rows(checked(send(wire, bind, execute, sync), b"I")) == reference
        audit(wire, "duckdb", delivery="materialized", scans=1,
              invocation=mode.replace("force_", "").replace("_plan", "_bind"), protocol="binary")
    query(wire, "SET plan_cache_mode=force_generic_plan")
    query(wire, "PREPARE sql_reuse(int) AS SELECT count(*) FROM cap_left WHERE k >= $1")
    assert data_rows(query(wire, "EXECUTE sql_reuse(2)")) == [(b"4",)]
    audit(wire, "duckdb", scans=1, invocation="sql_execute", protocol="text")
    explained = data_rows(query(wire, "EXPLAIN EXECUTE sql_reuse(2)"))
    assert explained and all(b"PgQiLocalSelect" not in row[0] for row in explained)
    query(wire, "SET pg_qi.routing_mode=off")
    assert data_rows(query(wire, "EXECUTE sql_reuse(2)")) == [(b"4",)]
    query(wire, "SET pg_qi.routing_mode=qualified")
    assert data_rows(query(wire, "EXECUTE sql_reuse(2)")) == [(b"4",)]
    audit(wire, "duckdb", scans=1)
    query(wire, "PREPARE explained_first(int) AS SELECT count(*) FROM cap_left WHERE k >= $1")
    assert data_rows(query(wire, "EXPLAIN EXECUTE explained_first(2)"))
    assert one_value(wire, "EXECUTE explained_first(2)") == b"4"
    audit(wire, "duckdb", scans=1, invocation="sql_execute")
    query(wire, "SET pg_qi.routing_mode=off")
    query(wire, "PREPARE cached_off(int) AS SELECT count(*) FROM cap_left WHERE k >= $1")
    assert one_value(wire, "EXECUTE cached_off(2)") == b"4"
    query(wire, "SET pg_qi.routing_mode=qualified")
    assert one_value(wire, "EXECUTE cached_off(2)") == b"4"
    audit(wire, "duckdb", scans=1, invocation="sql_execute")

    subject = "SELECT count(*) FROM cap_left WHERE k >= 2"
    for name, first_nested in (("cached_nested", True), ("cached_client", False)):
        query(wire, f"PREPARE {name} AS {subject}")
        nested = f"DO $$ BEGIN EXECUTE 'EXECUTE {name}'; END $$"
        if first_nested:
            before = receipt(wire)
            query(wire, nested)
            assert receipt(wire) == before
        before = receipt(wire)
        assert one_value(wire, f"EXECUTE {name}") == b"4"
        assert receipt(wire) != before
        audit(wire, "duckdb", scans=1, invocation="sql_execute")
        before = receipt(wire)
        query(wire, nested)
        assert receipt(wire) == before


def utility_contexts(wire):
    query(wire, "SET default_transaction_read_only=off")
    query(wire, "SET log_min_messages=debug1")
    before = receipt(wire)
    query(wire, """DO $$ DECLARE r record; BEGIN
        FOR r IN SELECT k FROM cap_left WHERE k = 2 LOOP
            ASSERT r.k = 2;
        END LOOP;
    END $$""")
    assert receipt(wire) == before

    query(wire, """CREATE FUNCTION pg_temp.utility_argument() RETURNS int LANGUAGE plpgsql AS $$
        DECLARE before text; r record;
        BEGIN
            before := current_setting('pg_qi.qualified_evidence');
            FOR r IN SELECT k FROM cap_left WHERE k = 2 LOOP
                ASSERT r.k = 2;
            END LOOP;
            ASSERT before = current_setting('pg_qi.qualified_evidence');
            RETURN 2;
        END $$""")
    query(wire, "PREPARE audited_argument(int) AS SELECT count(*) FROM cap_left WHERE k >= $1")
    execute = "EXECUTE audited_argument(pg_temp.utility_argument())"
    assert one_value(wire, execute) == b"4"
    assert data_rows(query(wire, "EXPLAIN (ANALYZE, COSTS OFF, TIMING OFF) " + execute))

    query(wire, """CREATE FUNCTION pg_temp.utility_default() RETURNS int STABLE LANGUAGE sql
                    AS 'SELECT count(*)::int FROM cap_left'""")
    query(wire, "CREATE TEMP TABLE utility_sink(a int, b int DEFAULT pg_temp.utility_default())")
    query(wire, "SET qi_select_test.alternate_provider=on")
    query(wire, "SET qi_select_test.allow_read_write=on")
    before = receipt(wire)
    assert one_value(wire, "SHOW qi_select_test.nested_native_plan") == b"off"
    copied = checked(send(wire, sql("COPY utility_sink(a) FROM STDIN"),
                          message(b"d", b"2\n"), message(b"c")), b"I")
    assert (b"C", b"COPY 1\0") in copied, copied
    assert receipt(wire) == before
    assert one_value(wire, "SHOW qi_select_test.nested_native_plan") == b"on"
    query(wire, "PREPARE audited_write(int) AS INSERT INTO utility_sink(a) VALUES ($1)")
    query(wire, "EXECUTE audited_write(pg_temp.utility_default())")
    assert receipt(wire) == before
    query(wire, "ALTER FUNCTION pg_temp.utility_argument() STABLE")
    query(wire, "ANALYZE utility_sink")
    query(wire, "UPDATE utility_sink SET a = a WHERE a = pg_temp.utility_argument()")
    assert receipt(wire) == before
    query(wire, "SET qi_select_test.alternate_provider=off")
    query(wire, "SET qi_select_test.allow_read_write=off")
    assert data_rows(query(wire, "SELECT * FROM utility_sink ORDER BY a")) == [(b"2", b"6"), (b"6", b"6")]

    # Bind checks a domain parameter with a cursor that repeats the client's
    # exact statement text. The cursor's executor is still nested.
    twin = "SELECT count(*) FROM cap_left WHERE k >= $1"
    query(wire, "CREATE FUNCTION utility_twin_check(v integer) RETURNS boolean STABLE LANGUAGE plpgsql AS $$\n"
                "DECLARE before text; r record;\n"
                "BEGIN\n"
                "    before := current_setting('pg_qi.qualified_evidence');\n"
                f"    FOR r IN {twin} LOOP\n"
                "        ASSERT r.count = 4;\n"
                "    END LOOP;\n"
                "    ASSERT before = current_setting('pg_qi.qualified_evidence');\n"
                "    RETURN true;\n"
                "END $$")
    query(wire, "CREATE DOMAIN utility_twin AS integer CHECK (utility_twin_check(VALUE))")
    twin_type = int(one_value(wire, "SELECT 'utility_twin'::regtype::oid"))
    before = receipt(wire)
    twin_result = checked(typed_read(wire, twin.encode(), [(twin_type, 1, struct.pack("!i", 2))], 0), b"I")
    assert data_rows(twin_result) == [(b"4",)], twin_result
    twin_receipt = receipt(wire)
    assert twin_receipt != before and twin_receipt.startswith(b"sequence="), twin_receipt
    twin_facts = dict(field.split("=", 1) for field in twin_receipt.decode().split(";"))
    assert twin_facts["invocation"] in ("custom_bind", "generic_bind"), twin_facts

    # A named Bind portal on the unnamed statement is the client's execution.
    named = message(b"P", b"\0SELECT count(*) FROM cap_left WHERE k >= 2\0" + struct.pack("!H", 0))
    named_bind = message(b"B", b"utility_named\0\0" + struct.pack("!HHH", 0, 0, 0))
    before = receipt(wire)
    named_result = checked(send(wire, named, named_bind, execute_named(b"utility_named", 0), message(b"S")), b"I")
    assert data_rows(named_result) == [(b"4",)], named_result
    named_receipt = receipt(wire)
    assert named_receipt != before and named_receipt.startswith(b"sequence="), named_receipt
    named_facts = dict(field.split("=", 1) for field in named_receipt.decode().split(";"))
    assert named_facts["invocation"] == "generic_bind", named_facts
    query(wire, "RESET log_min_messages")

    failed = "SELECT 1 / (k - k) FROM cap_left WHERE k = 1 FOR UPDATE"
    assert_error(send(wire, sql(failed)), b"22012")
    expect_failure(wire, b"22012", reason=b"native_executor", provider=b"none")

    query(wire, "SET default_transaction_read_only=on")
    before = receipt(wire)
    query(wire, """DO $$ DECLARE r record; BEGIN
        FOR r IN SELECT k FROM cap_left WHERE k = 2 FOR UPDATE LOOP
            RAISE EXCEPTION 'expected read-only SQLSTATE';
        END LOOP;
    EXCEPTION WHEN read_only_sql_transaction THEN NULL;
    END $$""")
    assert receipt(wire) == before

    copy = query(wire, "COPY (SELECT k FROM cap_left WHERE k = 2) TO STDOUT")
    assert [body for kind, body in copy if kind == b"d"] == [b"2\n"], copy
    assert receipt(wire) != before
    audit(wire, "postgresql", reason="context", scans=0)


def extended(wire, statement):
    """Run one statement through Parse, Bind and Execute on the unnamed portal."""
    return checked(send(wire, message(b"P", b"\0" + statement + b"\0" + struct.pack("!H", 0)),
                        message(b"B", b"\0\0" + struct.pack("!HHH", 0, 0, 0)),
                        execute_named(b"", 0), message(b"S")))


def client_statement_shapes(wire):
    """Client statements whose executors do not belong to a plain SELECT portal."""
    query(wire, "SET default_transaction_read_only=off")
    query(wire, "SET qi_select_test.allow_read_write=on")
    query(wire, "CREATE TEMP TABLE shape_queue(k int)")
    query(wire, "INSERT INTO shape_queue VALUES (1), (2), (3)")
    one_value(wire, "SELECT count(*) FROM cap_left WHERE k = 2")
    # A data-modifying CTE runs its SELECT through PortalRunMulti.
    deleted = query(wire, "WITH d AS (DELETE FROM shape_queue WHERE k = 1 RETURNING k) SELECT k FROM d")
    assert data_rows(deleted) == [(b"1",)], deleted
    assert receipt(wire) == b"not_observed;reason=side_effects;engine=postgresql"
    assert_error(send(wire, sql("WITH d AS (DELETE FROM shape_queue WHERE k = 2 RETURNING k) SELECT 1 / (k - k) FROM d")),
                 b"22012")
    expect_failure(wire, b"22012")
    # So does a SELECT that a rule adds to the client's INSERT.
    query(wire, "CREATE TEMP TABLE shape_rule(k int)")
    query(wire, "CREATE RULE shape_echo AS ON INSERT TO shape_rule DO ALSO SELECT count(*) FROM cap_left WHERE k >= 2")
    before = receipt(wire)
    echoed = query(wire, "INSERT INTO shape_rule VALUES (1)")
    assert data_rows(echoed) == [(b"4",)], echoed
    rule_receipt = receipt(wire)
    assert rule_receipt != before and rule_receipt.startswith(b"sequence="), rule_receipt
    query(wire, "SET qi_select_test.allow_read_write=off")
    query(wire, "SET default_transaction_read_only=on")

    # EXPLAIN without ANALYZE never runs the executor.
    assert data_rows(query(wire, "EXPLAIN SELECT count(*) FROM cap_left WHERE k >= 2"))
    assert receipt(wire) == b"not_observed;reason=explain;engine=postgresql"

    # Utilities that the extended protocol runs are the client's statements.
    query(wire, "BEGIN READ ONLY")
    extended(wire, b"DECLARE shape_cursor NO SCROLL CURSOR FOR SELECT count(*) FROM cap_left WHERE k >= 2")
    assert receipt(wire) == b"pending"
    fetched = extended(wire, b"FETCH 1 FROM shape_cursor")
    assert data_rows(fetched) == [(b"4",)], fetched
    audit(wire, "duckdb", scans=1, invocation="cursor")
    query(wire, "COMMIT")
    assert data_rows(extended(wire, b"EXECUTE sql_reuse(2)")) == [(b"4",)]
    audit(wire, "duckdb", scans=1, invocation="sql_execute")
    copied = extended(wire, b"COPY (SELECT k FROM cap_left WHERE k = 2) TO STDOUT")
    assert [body for kind, body in copied if kind == b"d"] == [b"2\n"], copied
    audit(wire, "postgresql", reason="context", scans=0)
    before = receipt(wire)
    assert data_rows(extended(wire, b"EXPLAIN (ANALYZE, COSTS OFF, TIMING OFF) SELECT count(*) FROM cap_left"))
    explained = receipt(wire)
    assert explained != before and explained != b"pending", explained

    # A client's cursor that nested code runs first still reports its decision. PL/pgSQL reads it through SPI.
    query(wire, "BEGIN READ ONLY")
    query(wire, "DECLARE shape_first NO SCROLL CURSOR FOR SELECT k FROM cap_left WHERE k <= 2")
    assert receipt(wire) == b"pending"
    query(wire, "DO $$ DECLARE r int; c refcursor := 'shape_first'; BEGIN FETCH c INTO r; END $$")
    first = receipt(wire)
    assert first.startswith(b"sequence="), first
    first_facts = dict(field.split("=", 1) for field in first.decode().split(";"))
    assert first_facts["invocation"] == "spi", first_facts
    assert len(data_rows(query(wire, "FETCH ALL FROM shape_first"))) == 1
    assert receipt(wire) == first
    query(wire, "COMMIT")
    # When that first run fails, the client's receipt records the failure.
    query(wire, "BEGIN READ ONLY")
    query(wire, "DECLARE shape_failed NO SCROLL CURSOR FOR SELECT 1 / (k - k) FROM cap_left WHERE k = 1")
    assert receipt(wire) == b"pending"
    assert_error(send(wire, sql("DO $$ DECLARE r int; c refcursor := 'shape_failed'; BEGIN FETCH c INTO r; END $$")),
                 b"22012", b"E")
    query(wire, "ROLLBACK")
    expect_failure(wire, b"22012")
    # The same holds for a cursor of the client's for which no decision was made.
    query(wire, "BEGIN READ WRITE")
    query(wire, "DECLARE shape_unrouted NO SCROLL CURSOR FOR SELECT 1 / (k - k) FROM cap_left WHERE k = 1 FOR UPDATE")
    assert receipt(wire) == b"not_observed;reason=side_effects;engine=postgresql", receipt(wire)
    assert_error(send(wire, sql("DO $$ DECLARE r int; c refcursor := 'shape_unrouted'; BEGIN FETCH c INTO r; END $$")),
                 b"22012", b"E")
    query(wire, "ROLLBACK")
    expect_failure(wire, b"22012", reason=b"native_executor", provider=b"none")
    # The role that a SECURITY DEFINER function takes on does not change who may read the receipt, which records the
    # failure of such a function and the decision of the client's cursor from its first run inside one.
    assert_error(send(wire, sql("SELECT qi_definer_fail()")), b"22012")
    expect_failure(wire, b"22012")
    query(wire, "BEGIN READ ONLY")
    query(wire, "DECLARE shape_definer NO SCROLL CURSOR FOR SELECT k FROM cap_left WHERE k <= 2")
    assert receipt(wire) == b"pending"
    query(wire, "DO $$ BEGIN PERFORM qi_definer_fetch('shape_definer'); END $$")
    assert receipt(wire).startswith(b"sequence="), receipt(wire)
    query(wire, "COMMIT")
    # So does the first run of a cursor that such a function fetches from a domain check while Bind reads a
    # parameter, where no executor is active.
    query(wire, "BEGIN READ WRITE")
    query(wire, "CREATE TEMP TABLE shape_sink(c qi_fetch_on_input)")
    query(wire, "DECLARE shape_bound NO SCROLL CURSOR FOR SELECT k FROM cap_left WHERE k <= 2")
    assert receipt(wire) == b"pending"
    cursor_name = b"shape_bound"
    parse = message(b"P", b"\0INSERT INTO shape_sink VALUES ($1)\0" + struct.pack("!H", 0))
    bind = message(b"B", b"\0\0" + struct.pack("!HHI", 0, 1, len(cursor_name)) + cursor_name + struct.pack("!H", 0))
    checked(send(wire, parse, bind, execute_named(b"", 0), message(b"S")), b"T")
    assert receipt(wire).startswith(b"sequence="), receipt(wire)
    query(wire, "ROLLBACK")
    # A SQL function's query has a carrier in a read-only transaction and starts its executor at every call. The
    # native plan of each call is freed when its executor ends, so many calls leave the backend's memory as it was.
    query(wire, "BEGIN READ ONLY")
    growth = int(one_value(wire, "SELECT cap_memory_growth(10000)"))
    query(wire, "COMMIT")
    assert growth < 1024 * 1024, growth


def repeatable_snapshot(wire, socket_dir):
    subject = "SELECT count(*) FROM cap_snapshot"
    query(wire, "SET pg_qi.routing_mode=off")
    query(wire, "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
    assert one_value(wire, subject) == b"2"
    with connect(socket_dir) as writer:
        query(writer, "INSERT INTO cap_snapshot VALUES (30)")
        query(writer, "DELETE FROM cap_constraint_history WHERE k = 1")
        query(writer, "ALTER TABLE cap_constraint_history VALIDATE CONSTRAINT octet_bound")
    query(wire, "SET pg_qi.routing_mode=qualified")
    assert one_value(wire, subject) == b"2"
    audit(wire, "duckdb", scans=1)
    query(wire, "SET log_min_messages=debug1")
    assert one_value(wire, "SELECT cap_nested_snapshot()") == b"2"
    assert one_value(wire, "SELECT label FROM cap_constraint_history WHERE k = 1") == b"old row"
    audit(wire, "postgresql", reason="transport", scans=0)
    query(wire, "COMMIT")
    assert one_value(wire, subject) == b"3"
    audit(wire, "duckdb", scans=1)
    assert one_value(wire, "SELECT cap_nested_snapshot()") == b"3"
    query(wire, "RESET log_min_messages")
    assert one_value(wire, "SELECT label FROM cap_constraint_history WHERE k = 2") == b"new"
    audit(wire, "duckdb", scans=1)


def types(wire):
    values = [
        (1700, 0, b"0.00000000000000000000000000000000000001"),
        (1043, 0, "é𐐀".encode()),
        (1082, 0, b"-infinity"),
        (1083, 0, b"24:00:00"),
        (1114, 0, b"2000-01-01 00:00:00.123456"),
        (1184, 0, b"2024-11-03 01:30:00.123456-04"),
        (2950, 0, b"63ad5352-c84b-47f8-bdf7-cea2e77ab181"),
        (114, 0, b'{ "x":1, "x":2 }'),
        (23, 0, None),
    ]
    sql = (b"SELECT count(*), $1, $2, $3, $4, $5, $6, $7, $8, $9"
           b" FROM cap_left")
    for output_format in (0, 1):
        query(wire, "SET pg_qi.routing_mode=off")
        expected = checked(typed_read(wire, sql, values, output_format), b"I")
        query(wire, "SET pg_qi.routing_mode=qualified")
        actual = checked(typed_read(wire, sql, values, output_format), b"I")
        assert actual == expected, (output_format, actual, expected)
        audit(wire, "duckdb", scans=1)
    binary_values = [(oid, 1, value) for (oid, _, _), value in zip(values, data_rows(expected)[0][1:])]
    assert checked(typed_read(wire, sql, binary_values, 1), b"I") == expected
    audit(wire, "duckdb", scans=1)
    assert compare(wire, "SELECT value FROM cap_json WHERE k = 1", scans=1) == [
        (b" " * 9000 + b'{ "x": 1, "x": 2 }',),
    ]
    compare(wire, "SELECT value FROM cap_json_normalized", "postgresql", reason="transport", scans=0)
    compare(wire, "SELECT count(*), '{\"x\": 1}'::jsonb FROM cap_left", "postgresql", reason="semantics", scans=0)
    query(wire, "SET duckdb.convert_unsupported_numeric_to_double=on")
    compare(wire, "SELECT count(*), 123456789012345678901234567890123456789::numeric FROM cap_left",
            "postgresql", reason="binding", scans=0)
    query(wire, "RESET duckdb.convert_unsupported_numeric_to_double")
    compare(wire, "SELECT count(*), 1::cap_domain FROM cap_left", "postgresql", reason="semantics", scans=0)
    compare(wire, "SELECT count(*), ARRAY[[1,2],[3,4]] FROM cap_left", "postgresql", reason="semantics", scans=0)
    compare(wire, "SELECT count(*), timestamp '294276-12-31 23:59:59' FROM cap_left",
            "postgresql", reason="binding", scans=0)


def stored_types(wire):
    query(wire, "SET TimeZone='America/New_York'")
    sql = b"SELECT amount, stamp, instant, uid, day, clock FROM cap_bounded_types WHERE k = $1"
    for key in (1, 2, 3):
        inputs = [(23, 1, struct.pack("!i", key))]
        for output_format in (0, 1):
            query(wire, "SET pg_qi.routing_mode=off")
            expected = checked(typed_read(wire, sql, inputs, output_format), b"I")
            query(wire, "SET pg_qi.routing_mode=qualified")
            actual = checked(typed_read(wire, sql, inputs, output_format), b"I")
            assert actual == expected, (key, output_format, actual, expected)
            # numeric is variable-width, so the read materialises.
            audit(wire, "duckdb", delivery="materialized", scans=1)
    compare(wire, "SELECT amount FROM cap_unproved_types", "postgresql", reason="transport", scans=0)
    compare(wire, "SELECT instant FROM cap_unproved_types", "postgresql", reason="transport", scans=0)
    query(wire, "RESET TimeZone")


VARCHAROID = 1043


def row_description(replies):
    """(name, type OID, type modifier, format) of each column in the one RowDescription among the replies."""
    body, = [payload for kind, payload in replies if kind == b"T"]
    count, = struct.unpack_from("!H", body)
    offset, columns = 2, []
    for _ in range(count):
        end = body.index(b"\0", offset)
        _, _, oid, _, typmod, output_format = struct.unpack_from("!IhIhiH", body, end + 1)
        columns.append((body[offset:end], oid, typmod, output_format))
        offset = end + 1 + 18
    assert offset == len(body), body
    return columns


def varchar150(wire):
    # The original goal's acceptance case: a varchar(150) column read through a literal and through a typed Bind
    # whose value is sent in text and in binary, with text and binary results. The payload has an ASCII value, 150
    # one-byte and 150 two-byte characters, a NULL, an empty value and accented words. Every run is delegated with
    # all three gates passed, returns PostgreSQL's replies byte for byte, and describes the column as VARCHAROID with
    # typmod 154 (150 plus the varlena header).
    literal = "SELECT k, v FROM cap_varchar150 WHERE v >= 'a' OR v = '' OR v IS NULL"
    bound = b"SELECT k, v FROM cap_varchar150 WHERE v >= $1 OR v = '' OR v IS NULL"
    runs = (
        ("literal", 0, "simple", lambda: query(wire, literal)),
        ("literal", 1, None, lambda: checked(typed_read(wire, literal.encode(), [], 1), b"I")),
    ) + tuple(
        (f"bind {'binary' if input_format else 'text'} value", output_format, None,
         lambda input_format=input_format, output_format=output_format: checked(
             typed_read(wire, bound, [(VARCHAROID, input_format, b"a")], output_format), b"I"))
        for input_format in (0, 1) for output_format in (0, 1)
    )
    for form, output_format, invocation, run in runs:
        query(wire, "SET pg_qi.routing_mode=off")
        expected = run()
        query(wire, "SET pg_qi.routing_mode=qualified")
        actual = run()
        assert actual == expected, (form, output_format, actual, expected)
        audit(wire, "duckdb", scans=1, invocation=invocation, protocol="binary" if output_format else "text")
        assert row_description(actual)[1] == (b"v", VARCHAROID, 154, output_format), row_description(actual)
        assert [row[1] for row in data_rows(actual)] == [
            b"a", b"x" * 150, "ž".encode() * 150, None, b"", "žluťoučký kůň".encode()], data_rows(actual)


def scan_statistics(directory):
    # A delegated read counts as one sequential scan of its table, as a native read does, although its bound heap scan
    # restarts for every 64-block range of the 4 million rows.
    subject = "SELECT count(*) FROM cap_signal WHERE k = -1"

    def sequential_scans(wire):
        # The forced flush happens when the backend goes idle after this statement.
        query(wire, "SELECT pg_stat_force_next_flush()")
        return int(one_value(wire, "SELECT seq_scan FROM pg_stat_user_tables WHERE relname = 'cap_signal'"))

    with connect(directory) as wire:
        # A parallel native plan would count one scan per process.
        for setting in ("default_transaction_read_only=on", "max_parallel_workers_per_gather=0"):
            query(wire, "SET " + setting)
        counts = [sequential_scans(wire)]
        for mode, engine in (("off", "postgresql"), ("qualified", "duckdb")):
            query(wire, "SET pg_qi.routing_mode=" + mode)
            assert data_rows(query(wire, subject)) == [(b"0",)]
            if mode == "qualified":
                audit(wire, engine, scans=1)
            query(wire, "SET pg_qi.routing_mode=off")
            counts.append(sequential_scans(wire))
    increments = [after - before for before, after in zip(counts, counts[1:])]
    assert increments == [1, 1], counts
    print("A native and a delegated whole-relation read each count one sequential scan")


def toast_lock_wait(directory):
    # REINDEX of a table's TOAST index holds an AccessExclusiveLock on that index for the whole rebuild, and the table's
    # owner may run it. A native read of an out-of-line value waits for the lock interruptibly, so lock_timeout ends it.
    # A delegated read holds interrupts inside DuckDB, so it must not wait there: it returns to PostgreSQL, whose plan
    # then waits and times out as a native read does.
    with connect(directory) as holder, connect(directory) as reader:
        index = one_value(holder, "SELECT indexrelid::regclass FROM pg_index WHERE indrelid = "
                                  "(SELECT reltoastrelid FROM pg_class WHERE oid = 'cap_toasted'::regclass)").decode()
        for setting in ("default_transaction_read_only=on", "pg_qi.routing_mode=qualified", "lock_timeout='1s'"):
            query(reader, "SET " + setting)
        query(holder, "BEGIN")
        query(holder, f"REINDEX INDEX {index}")
        started = time.monotonic()
        replies = send(reader, sql("SELECT label FROM cap_toasted WHERE k = 1"))
        elapsed = time.monotonic() - started
        query(holder, "ROLLBACK")
        assert_error(replies, b"55P03")
        assert elapsed < 10, elapsed
        expect_failure(reader, b"55P03", reason=b"resource_completion", provider=b"pg_duckdb")
        # As after any resource completion, this backend keeps the same plan native for a while.
        compare(reader, "SELECT label FROM cap_toasted WHERE k = 1", "postgresql", reason="resource_recent",
                scans=0, proposals=1)
    with connect(directory) as fresh:
        query(fresh, "SET default_transaction_read_only=on")
        compare(fresh, "SELECT label FROM cap_toasted WHERE k = 1", delivery="materialized", scans=1)
    print(f"A delegated read behind a reindexed TOAST index returned to PostgreSQL and timed out after "
          f"{elapsed:.3f} s")


def notices(replies, prefix):
    """The messages of the notices among the replies that start with prefix."""
    found = []
    for kind, payload in replies:
        if kind != b"N":
            continue
        fields = {field[:1]: field[1:] for field in payload.split(b"\0") if field}
        if fields.get(b"M", b"").startswith(prefix):
            found.append(fields[b"M"])
    return found


def heap_plan_lifecycle(wire):
    # The plan cache keeps the plans of prepared statements over a heap table. When the table's definition, a
    # privilege or its row security changes, a routed statement behaves as PostgreSQL's own. Each step runs the
    # statement with routing off and on, as the same role, and compares the replies; the DEBUG1 trace shows the
    # routed decision, because a role change resets the receipt.
    def change(statement):
        query(wire, "SET default_transaction_read_only=off")
        query(wire, statement)
        query(wire, "SET default_transaction_read_only=on")

    def both(statement, role=None):
        replies = []
        for mode in ("off", "qualified"):
            query(wire, f"SET pg_qi.routing_mode={mode}")
            if role:
                query(wire, f"SET ROLE {role}")
            query(wire, "SET client_min_messages=debug1")
            replies.append(send(wire, sql(statement)))
            query(wire, "RESET client_min_messages")
            if role:
                query(wire, "RESET ROLE")
        native, routed = replies
        assert data_rows(routed) == data_rows(native), (statement, role, native, routed)
        errors = [error_fields(r).get(b"C") if any(kind == b"E" for kind, _ in r) else None for r in replies]
        assert errors[0] == errors[1], (statement, role, errors)
        return routed, errors[1]

    def decision(routed):
        decided, = notices(routed, b"pg_qi SELECT sequence=")
        return dict(field.split(b"=", 1) for field in decided[len(b"pg_qi SELECT "):].split(b";"))

    query(wire, "SET plan_cache_mode=force_generic_plan")
    query(wire, "PREPARE lifecycle(integer) AS SELECT k, v FROM cap_lifecycle WHERE k = $1")
    routed, error = both("EXECUTE lifecycle(2)")
    assert error is None and data_rows(routed) == [(b"2", b"2")], routed
    first = decision(routed)
    assert (first[b"engine"], first[b"invocation"]) == (b"duckdb", b"sql_execute"), first
    # An index makes the cached generic plan invalid. The new native plan is decided again: the structure of the
    # native plan in the decision's workload differs.
    change("CREATE INDEX cap_lifecycle_k ON cap_lifecycle(k)")
    routed, error = both("EXECUTE lifecycle(2)")
    second = decision(routed)
    structure = [int(decided[b"workload"].split(b",")[NATIVE_STRUCTURE]) for decided in (first, second)]
    assert error is None and second[b"engine"] == b"duckdb" and structure[0] != structure[1], (first, second)
    # DDL that changes the result type leaves the prepared statement unusable, with PostgreSQL's error.
    change("ALTER TABLE cap_lifecycle ALTER COLUMN v TYPE bigint")
    assert both("EXECUTE lifecycle(2)")[1] == b"0A000"
    query(wire, "DEALLOCATE lifecycle")
    query(wire, "PREPARE lifecycle(integer) AS SELECT k, v FROM cap_lifecycle WHERE k = $1")
    assert decision(both("EXECUTE lifecycle(2)")[0])[b"engine"] == b"duckdb"
    # Privileges are checked at every executor start, before any provider is asked.
    for _ in range(2):
        routed, error = both("EXECUTE lifecycle(2)", "qi_analyst")
        assert error == b"42501", routed
        assert notices(routed, b"pg_qi SELECT failed stage=start sqlstate=42501"), routed
        assert not notices(routed, b"pg_qi SELECT proposal"), routed
        change("GRANT SELECT ON cap_lifecycle TO qi_analyst")
        routed, error = both("EXECUTE lifecycle(2)", "qi_analyst")
        assert error is None and decision(routed)[b"engine"] == b"duckdb", routed
        change("REVOKE SELECT ON cap_lifecycle FROM qi_analyst")
    # Row security: the replanned statement applies the policy, and a relation with row security stays native.
    change("GRANT SELECT ON cap_lifecycle TO qi_analyst")
    change("ALTER TABLE cap_lifecycle ENABLE ROW LEVEL SECURITY")
    change("CREATE POLICY cap_lifecycle_even ON cap_lifecycle FOR SELECT TO qi_analyst USING (k % 2 = 0)")
    for key, rows in ((2, [(b"2", b"2")]), (3, [])):
        routed, error = both(f"EXECUTE lifecycle({key})", "qi_analyst")
        assert error is None and data_rows(routed) == rows, routed
        assert (decision(routed)[b"engine"], decision(routed)[b"reason"]) == (b"postgresql", b"semantics"), routed
    routed, error = both("EXECUTE lifecycle(3)")
    assert data_rows(routed) == [(b"3", b"3")] and decision(routed)[b"reason"] == b"semantics", routed
    change("DROP POLICY cap_lifecycle_even ON cap_lifecycle")
    change("ALTER TABLE cap_lifecycle DISABLE ROW LEVEL SECURITY")
    routed, error = both("EXECUTE lifecycle(3)", "qi_analyst")
    assert data_rows(routed) == [(b"3", b"3")] and decision(routed)[b"engine"] == b"duckdb", routed
    change("REVOKE SELECT ON cap_lifecycle FROM qi_analyst")
    # Transaction boundaries: the statement is delegated at the top level of a read-only transaction. Inside a
    # savepoint the providers decline with reason context and the read stays native, and after the savepoint is
    # released it is delegated again. An aborted transaction refuses it with PostgreSQL's error.
    query(wire, "SET pg_qi.routing_mode=qualified")
    query(wire, "BEGIN READ ONLY")
    assert data_rows(query(wire, "EXECUTE lifecycle(2)")) == [(b"2", b"2")]
    audit(wire, "duckdb", scans=1, invocation="sql_execute")
    query(wire, "SAVEPOINT lifecycle_point")
    assert data_rows(query(wire, "EXECUTE lifecycle(2)")) == [(b"2", b"2")]
    audit(wire, "postgresql", reason="context", scans=0)
    query(wire, "ROLLBACK TO SAVEPOINT lifecycle_point")
    query(wire, "RELEASE SAVEPOINT lifecycle_point")
    assert data_rows(query(wire, "EXECUTE lifecycle(2)")) == [(b"2", b"2")]
    audit(wire, "duckdb", scans=1, invocation="sql_execute")
    assert_error(send(wire, sql("SELECT 1 / 0")), b"22012", b"E")
    assert_error(send(wire, sql("EXECUTE lifecycle(2)")), b"25P02", b"E")
    query(wire, "ROLLBACK")
    query(wire, "DEALLOCATE lifecycle")
    query(wire, "RESET plan_cache_mode")


def uncalibrated(wire):
    # A plan whose native cost is outside every window of the registered calibrations keeps no carrier: its executor
    # asks no site or provider, records reason uncalibrated and returns PostgreSQL's rows.
    statement = "SELECT count(*) FROM cap_left WHERE k = 2"
    query(wire, "SET pg_qi.routing_mode=off")
    native = data_rows(query(wire, statement))
    query(wire, "SET qi_select_test.uncalibrated_cost=on")
    query(wire, "SET pg_qi.routing_mode=qualified")
    query(wire, "SET client_min_messages=debug1")
    replies = query(wire, statement)
    query(wire, "RESET client_min_messages")
    assert data_rows(replies) == native, replies
    assert receipt(wire) == b"not_observed;reason=uncalibrated;engine=postgresql", receipt(wire)
    assert not notices(replies, b"pg_qi SELECT proposal"), replies
    # The same holds when a current provider attests native plans, which could otherwise propose without a carrier.
    query(wire, "SET qi_select_test.alternate_provider=on")
    query(wire, "SET client_min_messages=debug1")
    replies = query(wire, statement)
    query(wire, "RESET client_min_messages")
    query(wire, "SET qi_select_test.alternate_provider=off")
    assert data_rows(replies) == native, replies
    assert receipt(wire) == b"not_observed;reason=uncalibrated;engine=postgresql", receipt(wire)
    assert not notices(replies, b"pg_qi SELECT proposal"), replies
    query(wire, "SET qi_select_test.uncalibrated_cost=off")
    compare(wire, statement, scans=1, invocation="simple")


def collations(wire):
    # Text keeps its bytes in both directions under any collation, so plain output is delegated.
    for column in ("label", "code"):
        compare(wire, f"SELECT {column} FROM cap_linguistic WHERE k <= 2", scans=1)
    # The provider proves comparisons and sorts only under the bytewise C and POSIX collations.
    for column in ("label", "code"):
        compare(wire, f"SELECT count(*) FROM cap_linguistic WHERE {column} < 'b'",
                "postgresql", reason="semantics", scans=0)
        compare(wire, f"SELECT {column} FROM cap_linguistic WHERE k IS NOT NULL ORDER BY {column}",
                "postgresql", reason="semantics", scans=0)


def damaged_values(wire):
    # PostgreSQL reads only the values its plan needs and returns stored text unchecked. A materialising private
    # read that cannot convert a stored value returns to PostgreSQL before it exposes any row.
    for table, column in (("cap_damaged_text", "label"), ("cap_damaged_toast", "body")):
        rows = compare(wire, f"SELECT {column} FROM {table} WHERE k = 1 OR k = 3",
                       "postgresql", reason="source_data", scans=1)
        assert rows == [(b"one",), (b"three",)], rows
    rows = compare(wire, "SELECT label FROM cap_damaged_text", "postgresql", reason="source_data", scans=1)
    assert rows[1] == (b"bad\xff\xfe",), rows
    # A count reads no stored value.
    compare(wire, "SELECT count(*) FROM cap_damaged_toast", scans=1)
    # A comparison of a column whose values can be compressed or stored out of line stays above DuckDB's scan. As a
    # PostgreSQL qual it would read row 2's damaged value outside the protected read, which the native plan never
    # reads because k <> j fails first for that row.
    rows = compare(wire, "SELECT k FROM cap_damaged_pushed WHERE k <> j AND body > 'a'", "postgresql",
                   reason="source_data", scans=1)
    assert rows == [(b"1",), (b"3",)], rows
    # PLAIN storage does not keep a column's values uncompressed: an inline compressed value is stored as it is given.
    assert one_value(wire, "SELECT pg_column_compression(body) FROM cap_damaged_plain WHERE k = 2") == b"pglz"
    rows = compare(wire, "SELECT k FROM cap_damaged_plain WHERE k <> j AND body > 'a'", "postgresql",
                   reason="source_data", scans=1)
    assert rows == [(b"1",), (b"3",)], rows
    # Row 2's out-of-line value sits on a page that fails verification. The provider reads it inside an internal
    # subtransaction, whose rollback releases the TOAST read's relations, scan, buffer pin and buffer I/O before the
    # native plan runs. That plan reads only rows 1 and 3, and nothing is reported as leaked.
    subject = "SELECT k, body FROM cap_damaged_external WHERE k = 1 OR k = 3"
    query(wire, "SET pg_qi.routing_mode=off")
    native = query(wire, subject)
    query(wire, "SET pg_qi.routing_mode=qualified")
    routed = query(wire, subject)
    assert data_rows(routed) == data_rows(native) == [(b"1", b"one"), (b"3", b"three")], routed
    assert not warnings(native) and not warnings(routed), routed
    audit(wire, "postgresql", reason="source_data", scans=1)
    # Reading every row sends row 1 and then fails with PostgreSQL's own error, as natively, and the session goes on.
    every = sql("SELECT k, body FROM cap_damaged_external")
    query(wire, "SET pg_qi.routing_mode=off")
    native = send(wire, every)
    query(wire, "SET pg_qi.routing_mode=qualified")
    routed = send(wire, every)
    assert data_rows(routed) == data_rows(native) == [(b"1", b"one")], routed
    fields = (b"S", b"C", b"M")
    assert [error_fields(routed)[key] for key in fields] == [error_fields(native)[key] for key in fields], routed
    assert error_fields(native)[b"C"] == b"XX001" and routed[-1] == (b"Z", b"I"), routed
    assert not warnings(routed), routed
    assert one_value(wire, "SELECT count(*) FROM cap_damaged_external") == b"3"


def positioned(wire):
    # A read-only transaction can still update a temporary table through WHERE CURRENT OF, which cannot see a
    # provider's rows. The router keeps the cursor native before it asks any provider.
    query(wire, "SET default_transaction_read_only=off")
    query(wire, "CREATE TEMP TABLE cap_temp_cursor(k integer)")
    query(wire, "INSERT INTO cap_temp_cursor VALUES (1), (2)")
    query(wire, "SET default_transaction_read_only=on")
    query(wire, "BEGIN READ ONLY")
    query(wire, "DECLARE cap_temp_positioned NO SCROLL CURSOR FOR SELECT k FROM cap_temp_cursor")
    assert data_rows(query(wire, "FETCH 1 FROM cap_temp_positioned")) == [(b"1",)]
    audit(wire, "postgresql", reason="context", scans=0, proposals=0, invocation="cursor")
    query(wire, "COMMIT")


def nested_invocations(wire):
    # A PL/pgSQL loop reads its own SPI cursor. Its reads are SPI invocations whatever statement of the client
    # calls the function: a simple query, a Bind, an EXECUTE or a FETCH.
    query(wire, "SET default_transaction_read_only=off")
    query(wire, """CREATE FUNCTION pg_temp.loop_count() RETURNS bigint STABLE LANGUAGE plpgsql AS $$
        DECLARE r record; n bigint := 0;
        BEGIN
            FOR r IN SELECT k FROM cap_left WHERE k >= 2 LOOP
                n := n + 1;
            END LOOP;
            RETURN n;
        END $$""")
    query(wire, "PREPARE loop_execute AS SELECT pg_temp.loop_count()")
    query(wire, "SET default_transaction_read_only=on")

    def through_cursor():
        query(wire, "BEGIN READ ONLY")
        query(wire, "DECLARE loop_cursor NO SCROLL CURSOR FOR SELECT pg_temp.loop_count()")
        (value,), = data_rows(query(wire, "FETCH 1 FROM loop_cursor"))
        query(wire, "COMMIT")
        return value

    calls = (
        ("simple", lambda: one_value(wire, "SELECT pg_temp.loop_count()")),
        ("bind", lambda: data_rows(checked(typed_read(wire, b"SELECT pg_temp.loop_count()", [], 0), b"I"))[0][0]),
        ("execute", lambda: one_value(wire, "EXECUTE loop_execute")),
        ("cursor", through_cursor),
    )
    for name, call in calls:
        query(wire, "SET qi_select_test.last_nested_invocation='none'")
        assert call() == b"4", name
        assert one_value(wire, "SHOW qi_select_test.last_nested_invocation") == b"spi", name
    query(wire, "DEALLOCATE loop_execute")


def nested_out_of_line_read(wire):
    # A temporary-table INSERT uses its command ID before it calls the function. The function's read of an
    # out-of-line value runs in a subtransaction, which must not advance the INSERT's command counter.
    query(wire, "SET default_transaction_read_only=off")
    query(wire, """CREATE FUNCTION pg_temp.toasted_bounded() RETURNS text STABLE LANGUAGE plpgsql AS $$
        DECLARE r text; BEGIN SELECT bounded INTO r FROM cap_toasted WHERE k = 1; RETURN r; END $$""")
    query(wire, "CREATE TEMP TABLE toasted_sink(k integer, v text DEFAULT pg_temp.toasted_bounded())")
    query(wire, "SET default_transaction_read_only=on")
    query(wire, "SET client_min_messages=debug1")
    replies = query(wire, "INSERT INTO toasted_sink VALUES (1, pg_temp.toasted_bounded())")
    query(wire, "RESET client_min_messages")
    nested = [payload for kind, payload in replies if kind == b"N" and b"pg_qi nested SELECT " in payload]
    assert any(b"engine=duckdb reason=selected" in payload for payload in nested), nested
    assert one_value(wire, "SELECT octet_length(v) FROM toasted_sink WHERE k = 1") == b"14000"
    # While a command reports progress, as COPY does, reads decline, because their rollback would end that report.
    query(wire, "SET client_min_messages=debug1")
    copied = checked(send(wire, sql("COPY toasted_sink(k) FROM STDIN"), message(b"d", b"2\n"), message(b"c")), b"I")
    query(wire, "RESET client_min_messages")
    nested = [payload for kind, payload in copied if kind == b"N" and b"pg_qi nested SELECT " in payload]
    assert any(b"engine=postgresql reason=context" in payload for payload in nested), nested
    assert one_value(wire, "SELECT octet_length(v) FROM toasted_sink WHERE k = 2") == b"14000"


def receipt_attempts(wire):
    # With several providers the receipt keeps the last attempt's provider and reason. Here the test provider's
    # site has no free lease, because a cursor holds it, and pg_duckdb has no calibration for its build.
    for setting in ("alternate_provider", "alternate_values", "alternate_subtransaction", "alternate_role_changed"):
        query(wire, f"SET qi_select_test.{setting}=on")
    query(wire, "BEGIN READ ONLY")
    query(wire, "DECLARE held_lease NO SCROLL CURSOR FOR SELECT a FROM (VALUES (10, 3), (20, 1), (30, 2)) AS v(a, b) "
                "ORDER BY b")
    assert data_rows(query(wire, "FETCH 1 FROM held_lease")) == [(b"20",)]
    assert b"engine=test_engine" in receipt(wire), receipt(wire)
    query(wire, "SET LOCAL qi_select_test.stale_build=on")
    assert one_value(wire, "SELECT count(*) FROM cap_left WHERE k = 2") == b"1"
    facts = dict(field.split("=", 1) for field in receipt(wire).decode().split(";"))
    assert (facts["engine"], facts["reason"], facts["proposals"], facts["provider"]) == (
        "postgresql", "capacity", "0", "test_alternative"), facts
    query(wire, "COMMIT")
    for setting in ("alternate_provider", "alternate_values", "alternate_subtransaction", "alternate_role_changed"):
        query(wire, f"SET qi_select_test.{setting}=off")


def workload_identities(wire):
    cases = [
        ("SELECT count(*) FROM cap_left WHERE k >= 2", "SELECT count(*) FROM cap_left WHERE k <= 2"),
        ("SELECT count(*) FROM cap_left WHERE k IS NULL", "SELECT count(*) FROM cap_left WHERE k IS NOT NULL"),
        ("SELECT k FROM cap_left ORDER BY k ASC NULLS LAST", "SELECT k FROM cap_left ORDER BY k DESC NULLS LAST"),
        ("SELECT k FROM cap_left ORDER BY k ASC NULLS LAST", "SELECT k FROM cap_left ORDER BY k ASC NULLS FIRST"),
        ("SELECT count(*) FROM cap_left", "SELECT count(*) FROM cap_left WHERE k >= 2"),
    ]
    # Aliases, output names and which relation is read are not part of the shape.
    same_shape = [
        ("SELECT count(*) FROM cap_left WHERE k >= 2", "SELECT count(*) AS n FROM cap_left AS c WHERE c.k >= 2"),
        ("SELECT count(*) FROM cap_left WHERE k >= 2", "SELECT count(*) FROM cap_twin WHERE k >= 2"),
    ]
    for subject, renamed in same_shape:
        compare(wire, subject, scans=1)
        observed = dict(item.split("=", 1) for item in receipt(wire).decode().split(";"))
        native, provider = observed["workload"].split(",")[17:19]
        for setting, identity in (("expected_structure", native), ("expected_provider_structure", provider)):
            query(wire, f"SET qi_select_test.{setting}='{identity}'")
            compare(wire, renamed, scans=1)
            query(wire, "RESET qi_select_test." + setting)
    # The native scan returns whole rows, so a relation with other columns has another native shape.
    compare(wire, "SELECT count(*) FROM cap_left WHERE k >= 2", scans=1)
    observed = dict(item.split("=", 1) for item in receipt(wire).decode().split(";"))
    query(wire, "SET qi_select_test.expected_structure='%s'" % observed["workload"].split(",")[17])
    compare(wire, "SELECT count(*) FROM cap_right WHERE k >= 2", "postgresql", reason="profile_unknown", scans=0)
    query(wire, "RESET qi_select_test.expected_structure")
    for subject, changed in cases:
        compare(wire, subject, scans=1)
        observed = dict(item.split("=", 1) for item in receipt(wire).decode().split(";"))
        native, provider = observed["workload"].split(",")[17:19]
        for setting, identity in (("expected_structure", native), ("expected_provider_structure", provider)):
            query(wire, f"SET qi_select_test.{setting}='{identity}'")
            compare(wire, subject, scans=1)
            if "k >= 2" in subject:
                compare(wire, subject.replace("k >= 2", "k >= 3"), scans=1)
            compare(wire, changed, "postgresql", reason="profile_unknown", scans=0)
            query(wire, "RESET qi_select_test." + setting)
        compare(wire, changed, scans=1)


def partial_cursor(wire):
    query(wire, "BEGIN READ ONLY")
    query(wire, "DECLARE cap NO SCROLL CURSOR FOR SELECT k FROM cap_left WHERE k <= 2")
    first = data_rows(query(wire, "FETCH 1 FROM cap"))
    audit(wire, "duckdb", delivery="materialized", scans=1)
    query(wire, "SAVEPOINT midway")
    second = data_rows(query(wire, "SELECT cap_fetch('cap')"))
    assert sorted(first + second) == [(b"1",), (b"2",)], (first, second)
    assert data_rows(query(wire, "FETCH 1 FROM cap")) == []
    query(wire, "RELEASE SAVEPOINT midway")
    query(wire, "DECLARE shifted NO SCROLL CURSOR FOR SELECT k FROM cap_left WHERE k <= 2")
    first = data_rows(query(wire, "FETCH 1 FROM shifted"))
    audit(wire, "duckdb", delivery="materialized", scans=1)
    query(wire, "SET LOCAL ROLE cap_cursor_reader")
    second = data_rows(query(wire, "FETCH 1 FROM shifted"))
    assert sorted(first + second) == [(b"1",), (b"2",)], (first, second)
    query(wire, "RESET ROLE")
    query(wire, "COMMIT")


def streaming(wire):
    subject = "SELECT k FROM cap_stream"
    query(wire, "SET log_min_messages=debug1")
    assert len(compare(wire, subject, delivery="streaming", scans=1)) == 8300
    query(wire, "RESET log_min_messages")
    # An empty relation still has a bounded stream.
    assert compare(wire, "SELECT k FROM cap_empty", delivery="streaming", scans=1) == []
    # A stream carries only fixed-width values that cannot fail to convert after rows are sent. This text must
    # materialise, and its bound for a relation of this many pages exceeds the address space, so it stays native.
    assert len(compare(wire, "SELECT label FROM cap_stream", "postgresql", reason="resource", scans=0)) == 8300
    for setting, state in (("fail_scan", b"XX001"), ("cancel_scan", b"57014")):
        query(wire, "SET qi_select_test." + setting + "=on")
        assert_error(send(wire, sql(subject)), state)
        expect_failure(wire, state, reason=b"selected", provider=b"pg_duckdb")
        query(wire, "SET qi_select_test." + setting + "=off")
    query(wire, "SET qi_select_test.double_fault=on")
    failed = send(wire, sql(subject))
    assert len(data_rows(failed)) == 4, failed
    assert_error([reply for reply in failed if reply[0] != b"D"], b"XX001")
    assert one_value(wire, "SHOW qi_select_test.cleanup_fault_seen") == b"on"
    expect_failure(wire, b"XX001")
    query(wire, "SET qi_select_test.fail_release=on")
    failed = send(wire, sql(subject))
    assert len(data_rows(failed)) == 4, failed
    assert_error([reply for reply in failed if reply[0] != b"D"], b"XX001")
    assert one_value(wire, "SHOW qi_select_test.release_fault_seen") == b"on"
    expect_failure(wire, b"XX001")
    query(wire, "SET qi_select_test.fail_release=off")
    query(wire, "SET qi_select_test.double_fault=off")
    assert len(compare(wire, subject, delivery="streaming", scans=1)) == 8300


if __name__ == "__main__":
    with connect(sys.argv[1]) as wire:
        for setting in ("work_mem='4MB'", "jit=off", "max_parallel_workers_per_gather=0",
                        "enable_presorted_aggregate=off", "TimeZone='America/New_York'",
                        "default_transaction_read_only=on"):
            query(wire, "SET " + setting)
        # The private DuckDB instance that the first read starts adds no thread to the backend.
        assert threads(wire) == 1
        compare(wire, "SELECT count(*) FROM cap_left WHERE k = 2", scans=1, invocation="simple")
        assert threads(wire) == 1
        assert one_value(wire, "SHOW pg_qi.qualified_evidence_version") == b"1"
        query(wire, "SET duckdb.force_execution=on")
        # The first DuckDB statement of a session also runs pg_duckdb's own catalogue queries through SPI, which
        # are nested statements. The second runs only DuckDB's scans.
        query(wire, "SELECT count(*) FROM cap_left")
        query(wire, "SET client_min_messages=debug1")
        replies = query(wire, "SELECT count(*) FROM cap_left")
        state = receipt(wire)
        query(wire, "RESET client_min_messages")
        # pg_duckdb's planner runs this statement itself, through a scan its provider declares. The PostgreSQL
        # scans that DuckDB starts inside it are no user's statements and are not traced.
        assert state == b"not_observed;reason=downstream;engine=duckdb", state
        assert not [payload for kind, payload in replies if kind == b"N" and b"pg_qi nested SELECT" in payload], replies
        # Another library's upper-path hook makes pg_duckdb's registration not current, so it takes no candidates.
        # A plan that its own planner integration runs is still recorded with its engine.
        query(wire, "SET qi_select_test.upper_paths_hook=on")
        query(wire, "SET client_min_messages=debug1")
        replies = query(wire, "SELECT count(*) FROM cap_left")
        state = receipt(wire)
        query(wire, "RESET client_min_messages")
        query(wire, "SET qi_select_test.upper_paths_hook=off")
        assert state == b"not_observed;reason=downstream;engine=duckdb", state
        assert not [payload for kind, payload in replies if kind == b"N" and b"pg_qi nested SELECT" in payload], replies
        # Without its registration, pg_duckdb is a provider that pg_qi does not recognise, as a stock build is. Its
        # custom scan can run the plan in any engine, so neither the receipt nor a decision names PostgreSQL.
        # EXPLAIN without ANALYZE names the engine that would run the plan.
        assert data_rows(query(wire, "EXPLAIN SELECT count(*) FROM cap_left"))
        assert receipt(wire) == b"not_observed;reason=explain;engine=duckdb", receipt(wire)
        query(wire, "SET qi_select_test.hide_duckdb_registration=on")
        query(wire, "SELECT count(*) FROM cap_left")
        assert receipt(wire) == b"not_observed;reason=provider;engine=unknown", receipt(wire)
        assert data_rows(query(wire, "EXPLAIN SELECT count(*) FROM cap_left"))
        assert receipt(wire) == b"not_observed;reason=explain;engine=unknown", receipt(wire)
        query(wire, "SET qi_select_test.alternate_provider=on")
        query(wire, "SELECT count(*) FROM cap_left")
        facts = dict(field.split("=", 1) for field in receipt(wire).decode().split(";"))
        assert (facts["engine"], facts["reason"], facts["provider"]) == ("unknown", "plan", "test_alternative"), facts
        query(wire, "SET qi_select_test.alternate_provider=off")
        query(wire, "SET qi_select_test.hide_duckdb_registration=off")
        query(wire, "SET duckdb.force_execution=off")
        assert threads(wire) == 1
        # A DuckDB background worker could run the PostgreSQL scan away from the backend's thread.
        query(wire, "SELECT duckdb.raw_query('SET external_threads=0')")
        compare(wire, "SELECT count(*) FROM cap_left WHERE k = 2", "postgresql", reason="context", scans=0)
        query(wire, "SELECT duckdb.raw_query('SET external_threads=1')")
        compare(wire, "SELECT count(*) FROM cap_left WHERE k = 2", scans=1)

        query(wire, "SET pg_qi.routing_mode=qualified")
        query(wire, "DO $$ DECLARE x int; BEGIN x := 1; x := x + 1; ASSERT x = 2; END $$")
        prepared(wire)
        utility_contexts(wire)
        nested_invocations(wire)
        nested_out_of_line_read(wire)
        receipt_attempts(wire)
        client_statement_shapes(wire)
        query(wire, "SET qi_select_test.allow_read_write=on")
        query(wire, "SET default_transaction_read_only=off")
        assert data_rows(checked(typed_read(wire, b"SELECT count(*) FROM cap_left WHERE k >= $1",
                                            [(23, 1, struct.pack("!i", 2))], 1), b"I")) == [
            (struct.pack("!q", 4),)
        ]
        audit(wire, "duckdb", scans=1, invocation="generic_bind", protocol="binary")
        query(wire, "SET default_transaction_read_only=on")
        query(wire, "SET qi_select_test.allow_read_write=off")
        types(wire)
        stored_types(wire)
        collations(wire)
        varchar150(wire)
        heap_plan_lifecycle(wire)
        uncalibrated(wire)
        repeatable_snapshot(wire, sys.argv[1])
        compare(wire, "SELECT k FROM cap_left ORDER BY weight DESC NULLS FIRST, k ASC NULLS LAST",
                delivery="materialized", scans=1)
        compare(wire, "SELECT label FROM cap_left ORDER BY label NULLS FIRST", scans=1)
        compare(wire, "SELECT label, k FROM cap_left ORDER BY k", "postgresql", reason="semantics", scans=0)
        compare(wire, "SELECT label FROM cap_left WHERE k = 2", delivery="materialized", scans=1)
        compare(wire, "SELECT k, weight FROM cap_left WHERE k = 2", delivery="streaming", scans=1)
        assert int(one_value(wire, "SELECT pg_relation_size(reltoastrelid) "
                                   "FROM pg_class WHERE oid = 'cap_toasted'::regclass")) > 0
        compare(wire, "SELECT label FROM cap_toasted WHERE k = 1", delivery="materialized", scans=1)
        compare(wire, "SELECT bounded FROM cap_toasted WHERE k = 1", delivery="materialized", scans=1)
        compare(wire, "SELECT unbounded FROM cap_toasted WHERE k = 1", "postgresql", reason="transport", scans=0)
        assert one_value(wire, "SELECT pg_column_compression(value) FROM cap_plain_copy") == b"pglz"
        assert compare(wire, "SELECT value FROM cap_plain_copy", "postgresql", reason="transport",
                       scans=0) == [(b"a" * 60000,)]
        streaming(wire)
        damaged_values(wire)
        positioned(wire)
        compare(wire, "SELECT count(*) FROM cap_left WHERE label >= 'é'", scans=1)
        compare(wire, "SELECT count(*) FROM cap_toasted WHERE bounded >= 'a'", "postgresql",
                reason="semantics", scans=0)
        compare(wire, "SELECT bounded FROM cap_toasted ORDER BY bounded", "postgresql",
                reason="semantics", scans=0)
        partial_cursor(wire)

        query(wire, "SET qi_select_test.require_pushdown=on")
        compare(wire, "SELECT count(*) FROM cap_left l JOIN cap_right r ON l.k = r.k WHERE l.weight >= 20",
                delivery="materialized", scans=2)
        query(wire, "SET qi_select_test.require_pushdown=off")
        compare(wire, "SELECT count(DISTINCT r.k ORDER BY r.k) FILTER (WHERE r.weight > 2)"
                      " FROM cap_left l JOIN cap_right r ON l.k = r.k WHERE l.weight >= 20", scans=2)
        compare(wire, "SELECT count(*) FROM (SELECT k FROM cap_left WHERE weight >= 20) AS l"
                      " JOIN cap_right r ON l.k = r.k", scans=2)
        cte_subject = ("WITH l AS (SELECT k FROM cap_left WHERE weight >= 20)"
                       " SELECT count(DISTINCT r.k ORDER BY r.k) FILTER (WHERE r.weight > 2)"
                       " FROM l JOIN cap_right r ON l.k = r.k")
        compare(wire, cte_subject, scans=2)
        compare(wire, cte_subject.replace(" AS (", " AS MATERIALIZED ("),
                "postgresql", reason="semantics", scans=0)

        compare(wire, "SELECT count(*) FROM cap_left l LEFT JOIN cap_right r ON l.k = r.k",
                "postgresql", reason="semantics", scans=0)
        compare(wire, "SELECT count(*) FROM cap_owner_view WHERE k >= 2", "postgresql", reason="semantics", scans=0)
        compare(wire, "SELECT count(*) FROM cap_rls", "postgresql", reason="semantics", scans=0)
        compare(wire, "SELECT count(*) FROM cap_left WHERE k + 1 = 2", "postgresql", reason="semantics", scans=0)
        compare(wire, "SELECT count(*) FROM cap_left WHERE cap_volatile(k) = 2",
                "postgresql", reason="volatile", scans=0)
        # The aggregate's own entry is immutable; its transition function is not.
        compare(wire, "SELECT cap_volatile_sum(k) FROM cap_left", "postgresql", reason="volatile", scans=0)
        compare(wire, "SELECT count(*), 1::cap_volatile_domain FROM cap_left", "postgresql", reason="volatile", scans=0)
        query(wire, "SET default_transaction_read_only=off")
        assert data_rows(query(wire, "SELECT nextval('cap_sequence')")) == [(b"1",)]
        audit(wire, "postgresql", reason="volatile", scans=0)
        assert data_rows(query(wire, "SELECT k FROM cap_left WHERE k = 2 FOR UPDATE")) == [(b"2",)]
        assert receipt(wire) == b"not_observed;reason=side_effects;engine=postgresql"
        query(wire, "SET default_transaction_read_only=on")

        alias = "SELECT count(*) FROM cap_left WHERE k OPERATOR(public.===) 2"
        compare(wire, alias, "postgresql", reason="semantics", scans=0)
        oid = one_value(wire, "SELECT 'public.===(integer,integer)'::regoperator::oid").decode()
        query(wire, "SET qi_select_test.alias_oid=" + oid)
        query(wire, "SET qi_select_test.stale_operation=on")
        compare(wire, alias, "postgresql", reason="attestation", scans=0)
        query(wire, "SET qi_select_test.stale_operation=off")
        compare(wire, alias, scans=1, proposals=2)
        composite = ("SELECT count(DISTINCT r.k ORDER BY r.k) FILTER (WHERE pg_catalog.int4gt(r.weight, 2))"
                     " FROM cap_left l JOIN cap_right r ON l.k = r.k"
                     " WHERE l.weight OPERATOR(public.===) 20")
        compare(wire, composite, "postgresql", reason="semantics", scans=0)
        query(wire, "SET qi_select_test.comparison_function=on")
        compare(wire, composite, scans=2, proposals=2)
        for attestation in ("stale_operation", "stale_function"):
            query(wire, "SET qi_select_test." + attestation + "=on")
            compare(wire, composite, "postgresql", reason="attestation", scans=0)
            query(wire, "SET qi_select_test." + attestation + "=off")
        query(wire, "RESET qi_select_test.alias_oid")

        workload_identities(wire)
        subject = "SELECT count(*) FROM cap_left WHERE k >= 2"
        query(wire, "SET enable_seqscan=off")
        native_plan = data_rows(query(wire, "EXPLAIN " + subject))
        assert any(b"Index" in row[0] for row in native_plan), native_plan
        compare(wire, subject, scans=1)
        query(wire, "RESET enable_seqscan")
        # The read uses pg_duckdb's started DuckDB instance here and declares its temporary-storage limit as spill.
        for bound in ("resource_veto", "memory_veto", "spill_veto"):
            query(wire, "SET qi_select_test." + bound + "=on")
            compare(wire, subject, "postgresql", reason="resource", scans=0)
            query(wire, "SET qi_select_test." + bound + "=off")
        query(wire, "SET qi_select_test.benefit_veto=on")
        compare(wire, subject, "postgresql", reason="unfavourable", scans=0)
        query(wire, "SET qi_select_test.benefit_veto=off")
        for condition in ("cache_uncovered", "runtime_changed"):
            query(wire, "SET qi_select_test." + condition + "=on")
            compare(wire, subject, "postgresql", reason="profile_unknown", scans=0)
            query(wire, "SET qi_select_test." + condition + "=off")
        query(wire, "SET qi_select_test.stats_unconfident=on")
        compare(wire, subject, "postgresql", reason="stats_unconfident", scans=0)
        query(wire, "SET qi_select_test.stats_unconfident=off")
        # A saving that the independent held-out pairs do not confirm keeps the native plan.
        query(wire, "SET qi_select_test.heldout_wins=32")
        compare(wire, subject, "postgresql", reason="within_margin", scans=0)
        query(wire, "SET qi_select_test.heldout_pairs=4")
        query(wire, "SET qi_select_test.heldout_wins=4")
        compare(wire, subject, "postgresql", reason="margin_unvalidated", scans=0)
        query(wire, "RESET qi_select_test.heldout_wins")
        query(wire, "RESET qi_select_test.heldout_pairs")
        query(wire, "SET qi_select_test.overlapping_windows=on")
        compare(wire, subject, "postgresql", reason="profile_ambiguous", scans=0)
        query(wire, "SET qi_select_test.overlapping_windows=off")
        compare(wire, subject, scans=1)
        query(wire, "SET qi_select_test.alternate_provider=on")
        compare(wire, subject, scans=1, proposals=2)
        query(wire, "SET qi_select_test.alternate_provider=off")
        query(wire, "SET log_min_messages=debug1")
        assert data_rows(query(wire, "SELECT cap_nested()")) == [(b"6",)]
        assert data_rows(query(wire, "SELECT cap_no_carrier()")) == [(b"7",)]
        query(wire, """DO $$ DECLARE n bigint; BEGIN
            SELECT count(*) INTO n FROM cap_left;
            ASSERT n = 6;
        END $$""")
        before = receipt(wire)
        query(wire, """DO $$ BEGIN
            PERFORM 1 / (k - k) FROM cap_left WHERE k = 1;
            RAISE EXCEPTION 'expected division by zero';
        EXCEPTION WHEN division_by_zero THEN NULL;
        END $$""")
        assert receipt(wire) == before
        query(wire, """DO $$ BEGIN
            PERFORM k FROM cap_left WHERE k = 2 FOR UPDATE;
            RAISE EXCEPTION 'expected read-only SQLSTATE';
        EXCEPTION WHEN read_only_sql_transaction THEN NULL;
        END $$""")
        assert receipt(wire) == before
        query(wire, "RESET log_min_messages")
    capacity_subject = ("SELECT count(DISTINCT a), count(DISTINCT b), count(DISTINCT c), count(DISTINCT d)"
                        " FROM cap_capacity_input")
    with connect(sys.argv[1]) as constrained:
        query(constrained, "SET default_transaction_read_only=on")
        query(constrained, "SET duckdb.max_memory=8")
        query(constrained, "SET statement_timeout='1s'")
        compare(constrained, capacity_subject, "postgresql", reason="deadline", scans=0)
        query(constrained, "RESET statement_timeout")
        query(constrained, "SET qi_select_test.fail_candidate_cleanup=on")
        assert_error(send(constrained, sql(capacity_subject)), b"XX002")
        assert one_value(constrained, "SHOW qi_select_test.cleanup_fault_seen") == b"on"
        expect_failure(constrained, b"XX002")
        query(constrained, "SET qi_select_test.fail_candidate_cleanup=off")
        assert compare(constrained, capacity_subject, "postgresql", reason="resource_completion", scans=1,
                       proposals=1) == [(b"150000",) * 4]
        variant = capacity_subject + " WHERE a >= 10"
        compare(constrained, variant, "postgresql", reason="resource_completion", scans=1, proposals=1)
        compare(constrained, capacity_subject, "postgresql", reason="resource_recent", scans=0, proposals=1)
        compare(constrained, variant, "postgresql", reason="resource_recent", scans=0, proposals=1)
    with connect(sys.argv[1]) as ample:
        query(ample, "SET default_transaction_read_only=on")
        compare(ample, capacity_subject, delivery="materialized", scans=1)
    # pg_duckdb disables its own instance's local file system for roles without the server file roles, and
    # duckdb.disabled_filesystems does so for anyone. A spill to its temporary directory then fails, so a read
    # through that instance declares no spill. This read runs out of memory before it would spill, which returns
    # it to PostgreSQL.
    with connect(sys.argv[1]) as no_spill:
        for setting in ("default_transaction_read_only=on", "duckdb.max_memory=8",
                        "duckdb.disabled_filesystems='LocalFileSystem'", "duckdb.force_execution=on"):
            query(no_spill, "SET " + setting)
        query(no_spill, "SELECT count(*) FROM cap_left")
        query(no_spill, "SET duckdb.force_execution=off")
        assert compare(no_spill, capacity_subject, "postgresql", reason="resource_completion", scans=1,
                       proposals=1) == [(b"150000",) * 4]
        facts = dict(field.split("=", 1) for field in receipt(no_spill).decode().split(";"))
        assert facts["workload"].split(",")[SPILL_BYTES] == "0", facts
    # A join that DuckDB has to spill at 32 MB uses the temporary directory of pg_duckdb's instance and is
    # delegated. With that instance's local file system disabled, the spill fails with a permission error, which
    # returns the read to PostgreSQL as well.
    spill_subject = "SELECT count(*) FROM cap_spill_left l JOIN cap_spill_right r ON l.a = r.b"
    for disabled in ("", "LocalFileSystem"):
        with connect(sys.argv[1]) as spilling:
            for setting in ("default_transaction_read_only=on", "duckdb.max_memory=32",
                            "duckdb.disabled_filesystems='%s'" % disabled, "duckdb.force_execution=on"):
                query(spilling, "SET " + setting)
            query(spilling, "SELECT count(*) FROM cap_left")
            query(spilling, "SET duckdb.force_execution=off")
            if disabled:
                rows = compare(spilling, spill_subject, "postgresql", reason="resource_completion", proposals=1)
            else:
                rows = compare(spilling, spill_subject, delivery="materialized", scans=2)
            assert rows == [(b"1000000",)], rows
            facts = dict(field.split("=", 1) for field in receipt(spilling).decode().split(";"))
            assert (facts["workload"].split(",")[SPILL_BYTES] == "0") == bool(disabled), facts
    # A stream runs only in free DuckDB memory: an eviction would come after rows were sent, and it fails when the
    # instance cannot spill. The working set of this stream does not fit in 2 MB, so the read materialises there.
    wide_subject = "SELECT " + ", ".join("c%d" % column for column in range(1, 17)) + " FROM cap_wide_stream"
    with connect(sys.argv[1]) as tight:
        for setting in ("default_transaction_read_only=on", "duckdb.max_memory=2",
                        "duckdb.disabled_filesystems='LocalFileSystem'", "duckdb.force_execution=on"):
            query(tight, "SET " + setting)
        query(tight, "SELECT count(*) FROM cap_left")
        query(tight, "SET duckdb.force_execution=off")
        assert len(compare(tight, wide_subject, delivery="materialized", scans=1)) == 8300
    with connect(sys.argv[1]) as roomy:
        query(roomy, "SET default_transaction_read_only=on")
        assert len(compare(roomy, wide_subject, delivery="streaming", scans=1)) == 8300
    # A role without USAGE on a table's schema reads the table through a SECURITY INVOKER view, as PostgreSQL
    # allows, and the read is delegated. The receipt is for superusers; the analyst sees the decision's trace.
    with connect(sys.argv[1], user=b"qi_analyst") as analyst:
        query(analyst, "SET default_transaction_read_only=on")
        query(analyst, "SET client_min_messages=debug1")
        replies = query(analyst, "SELECT count(*) FROM cap_invoker_view WHERE k >= 2")
        assert data_rows(replies) == [(b"9",)], replies
        decisions = [payload for kind, payload in replies if kind == b"N" and b"pg_qi SELECT sequence=" in payload]
        assert len(decisions) == 1 and b";engine=duckdb;" in decisions[0], replies
        assert receipt(analyst) == b"denied", receipt(analyst)
    # Asynchronous I/O threads take no scan tasks, but they would live as long as the backend. This session keeps
    # the malloc arenas of its short-lived threads away from the other checks.
    with connect(sys.argv[1]) as pooled:
        for setting in ("work_mem='4MB'", "jit=off", "max_parallel_workers_per_gather=0",
                        "default_transaction_read_only=on", "pg_qi.routing_mode=qualified"):
            query(pooled, "SET " + setting)
        query(pooled, "SET duckdb.force_execution=on")
        query(pooled, "SELECT count(*) FROM cap_left")
        query(pooled, "SET duckdb.force_execution=off")
        assert threads(pooled) == 1
        compare(pooled, "SELECT count(*) FROM cap_left WHERE k = 2", scans=1)
        query(pooled, "SELECT duckdb.raw_query('SET async_threads=2')")
        settled_threads(pooled, 3)
        compare(pooled, "SELECT count(*) FROM cap_left WHERE k = 2", "postgresql", reason="context", scans=0)
        query(pooled, "SELECT duckdb.raw_query('SET async_threads=0')")
        settled_threads(pooled, 1)
        compare(pooled, "SELECT count(*) FROM cap_left WHERE k = 2", scans=1)
    # A pushed qual that rejects every row makes one scan call read the whole relation. Interrupts other than cancel,
    # termination and timeouts are served between the bound scan's 64-block ranges, as a native heap scan serves them
    # at each page. So a request to log the backend's memory contexts, repeated while the read runs, is answered many
    # times during the read, not once at its end.
    server_log = Path(sys.argv[1]).parent / "postmaster.log"
    with connect(sys.argv[1]) as reader, connect(sys.argv[1]) as signaller:
        for setting in ("default_transaction_read_only=on", "pg_qi.routing_mode=qualified"):
            query(reader, "SET " + setting)
        pid = int(one_value(reader, "SELECT pg_backend_pid()"))
        offset = server_log.stat().st_size
        finished = threading.Event()
        requests = []
        failures = []

        def request_dumps():
            try:
                while not finished.is_set():
                    assert one_value(signaller, f"SELECT pg_log_backend_memory_contexts({pid})") == b"t"
                    requests.append(time.monotonic())
                    time.sleep(0.005)
            except Exception as error:  # reported by the main thread
                failures.append(error)

        reader.write(sql("SELECT count(*) FROM cap_signal WHERE k = -1"))
        reader.flush()
        thread = threading.Thread(target=request_dumps)
        started = time.monotonic()
        thread.start()
        replies = checked(batch(reader))
        elapsed = time.monotonic() - started
        finished.set()
        thread.join()
        assert not failures, failures
        assert data_rows(replies) == [(b"0",)], replies
        decision = receipt(reader)
        assert b";engine=duckdb;" in decision and b";reason=selected;" in decision, decision
        with server_log.open("rb") as log:
            log.seek(offset)
            dumps = log.read().count(f"logging memory contexts of PID {pid}".encode())
        assert dumps >= 10, (dumps, len(requests), elapsed, decision)
        print(f"Interrupt requests during a whole-relation scan call: {len(requests)} sent, {dumps} served, "
              f"{elapsed:.3f} s")
    scan_statistics(sys.argv[1])
    toast_lock_wait(sys.argv[1])
    # A client that leaves while a stream's scan call runs. The connection check falls due inside DuckDB, which holds
    # its client context lock for the call, and process exit closes the stream, which takes that lock again. So the
    # lost connection must stop the read and end the backend after DuckDB has returned, as a native read ends it.
    subject = "SELECT k FROM cap_signal WHERE k < 0"
    with connect(sys.argv[1]) as observer:
        for setting in ("default_transaction_read_only=on", "pg_qi.routing_mode=qualified"):
            query(observer, "SET " + setting)
        assert compare(observer, subject, delivery="streaming", scans=1) == []
        offset = server_log.stat().st_size
        with connect(sys.argv[1]) as client:
            for setting in ("default_transaction_read_only=on", "pg_qi.routing_mode=qualified",
                            "client_connection_check_interval='100ms'"):
                query(client, "SET " + setting)
            pid = int(one_value(client, "SELECT pg_backend_pid()"))
            client.write(sql(subject))
            client.flush()
        started = time.monotonic()
        while one_value(observer, f"SELECT count(*) FROM pg_stat_activity WHERE pid = {pid}") != b"0":
            assert time.monotonic() - started < 30, data_rows(query(
                observer, f"SELECT state, wait_event_type, wait_event FROM pg_stat_activity WHERE pid = {pid}"))
            time.sleep(0.1)
        elapsed = time.monotonic() - started
        with server_log.open("rb") as log:
            log.seek(offset)
            ended = [line for line in log.read().splitlines() if f"[{pid}]".encode() in line]
        assert any(b"FATAL:  connection to client lost" in line for line in ended), ended
        print(f"A client lost during a stream's scan call ended backend {pid} after {elapsed:.3f} s")
    print("Qualified provider modes, type parity, JOIN/pushdown, cached plans and decision gates verified")
