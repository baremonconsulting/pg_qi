#!/usr/bin/env python3
"""Exercise cursor and wire invariants with an independent test provider."""

import struct
import sys

from protocol import assert_error, checked, connect, data_rows, message, one_value, query, send, sql, typed_read
from qualified_protocol import execute_named, expect_failure


ORDERED = "SELECT a FROM (VALUES (10, 3), (20, 1), (30, 2)) AS v(a, b) ORDER BY b"


def evidence(wire, engine, **expected):
    audit = one_value(wire, "SHOW pg_qi.qualified_evidence")
    facts = dict(field.split("=", 1) for field in audit.decode().split(";"))
    assert facts["engine"] == engine, facts
    for key, value in expected.items():
        assert facts[key] == value, facts
    if engine == "test_engine":
        assert all(facts[gate] == "pass" for gate in ("eligible", "safe", "beneficial")), facts


def fetch(wire, command, *values):
    assert data_rows(query(wire, command)) == [(value,) for value in values], command


with connect(sys.argv[1]) as wire:
    # This provider can resume a portal in a subtransaction and under another role when it says so.
    for setting in ("work_mem='4MB'", "default_transaction_read_only=on",
                    "pg_qi.routing_mode=qualified", "qi_select_test.alternate_provider=on",
                    "qi_select_test.alternate_values=on", "qi_select_test.alternate_subtransaction=on",
                    "qi_select_test.alternate_role_changed=on"):
        query(wire, "SET " + setting)

    fetch(wire, ORDERED, b"20", b"30", b"10")
    evidence(wire, "test_engine", invocation="simple", protocol="text")
    # This provider declares that it may spill, and the site grants no temporary storage.
    query(wire, "SET qi_select_test.spill_veto=on")
    fetch(wire, ORDERED, b"20", b"30", b"10")
    evidence(wire, "postgresql", reason="resource")
    query(wire, "SET qi_select_test.spill_veto=off")
    assert one_value(wire, "SELECT cap_nested_values()") == b"203010"
    assert one_value(wire, "SHOW qi_select_test.nested_native_selected") == b"on"
    for setting, reason in (("alternate_bad_plan", "plan_evidence"),
                            ("alternate_missing_source_value", "transport")):
        query(wire, "SET qi_select_test." + setting + "=on")
        fetch(wire, ORDERED, b"20", b"30", b"10")
        evidence(wire, "postgresql", reason=reason)
        query(wire, "SET qi_select_test." + setting + "=off")

    for fault in ("missing", "wrong_provider", "copied_request", "no_token", "zero_fingerprint", "bad_delivery"):
        query(wire, "SET qi_select_test.alternate_vote_fault=" + fault)
        fetch(wire, "SELECT 42", b"42")
        evidence(wire, "postgresql", reason="provider_contract", provider_scans="0")
    query(wire, "SET qi_select_test.alternate_vote_fault=unapproved")
    assert_error(send(wire, sql("SELECT 42")), b"XX000")
    expect_failure(wire, b"XX000", reason=b"provider", provider=b"test_alternative")
    query(wire, "SET qi_select_test.alternate_vote_fault=none")
    fetch(wire, "SELECT 42", b"42")
    evidence(wire, "test_engine", reason="selected")
    print("Provider contract refusals, unapproved commitment SQLSTATE and lease recovery verified")

    query(wire, "BEGIN READ ONLY")
    query(wire, "DECLARE cap_scroll SCROLL CURSOR FOR " + ORDERED)
    fetch(wire, "FETCH 2 FROM cap_scroll", b"20", b"30")
    evidence(wire, "test_engine", invocation="cursor", protocol="text")
    query(wire, "MOVE ABSOLUTE 0 FROM cap_scroll")
    fetch(wire, "FETCH ALL FROM cap_scroll", b"20", b"30", b"10")
    fetch(wire, "FETCH BACKWARD 2 FROM cap_scroll", b"10", b"30")
    query(wire, "CLOSE cap_scroll")
    query(wire, "DECLARE cap_binary BINARY NO SCROLL CURSOR FOR " + ORDERED)
    fetch(wire, "FETCH 1 FROM cap_binary", struct.pack("!i", 20))
    evidence(wire, "test_engine", invocation="cursor", protocol="binary")
    query(wire, "COMMIT")

    query(wire, "BEGIN READ ONLY")
    query(wire, "DECLARE cap_hold SCROLL CURSOR WITH HOLD FOR " + ORDERED)
    fetch(wire, "FETCH 1 FROM cap_hold", b"20")
    evidence(wire, "test_engine", invocation="cursor")
    query(wire, "COMMIT")
    fetch(wire, "FETCH ALL FROM cap_hold", b"30", b"10")
    query(wire, "MOVE ABSOLUTE 0 FROM cap_hold")
    fetch(wire, "FETCH ALL FROM cap_hold", b"20", b"30", b"10")
    query(wire, "CLOSE cap_hold")

    # COMMIT runs a holdable cursor that was never fetched into its hold store.
    query(wire, "BEGIN READ ONLY")
    query(wire, "DECLARE cap_persist NO SCROLL CURSOR WITH HOLD FOR " + ORDERED)
    assert one_value(wire, "SHOW pg_qi.qualified_evidence") == b"pending"
    query(wire, "COMMIT")
    evidence(wire, "test_engine", invocation="cursor")
    fetch(wire, "FETCH ALL FROM cap_persist", b"20", b"30", b"10")
    query(wire, "CLOSE cap_persist")

    # A holdable cursor that nested code declares stays nested when COMMIT persists it.
    before = one_value(wire, "SHOW pg_qi.qualified_evidence")
    query(wire, "DO $$ BEGIN EXECUTE 'DECLARE cap_nested_hold NO SCROLL CURSOR WITH HOLD FOR " + ORDERED + "'; END $$")
    assert one_value(wire, "SHOW pg_qi.qualified_evidence") == before
    fetch(wire, "FETCH ALL FROM cap_nested_hold", b"20", b"30", b"10")
    assert one_value(wire, "SHOW pg_qi.qualified_evidence") == before
    query(wire, "CLOSE cap_nested_hold")

    query(wire, "SET qi_select_test.alternate_stream_without_resume=on")
    query(wire, "BEGIN READ ONLY")
    query(wire, "DECLARE cap_rewind SCROLL CURSOR FOR " + ORDERED)
    fetch(wire, "FETCH ALL FROM cap_rewind", b"20", b"30", b"10")
    evidence(wire, "postgresql", reason="capability")
    fetch(wire, "FETCH BACKWARD 2 FROM cap_rewind", b"10", b"30")
    query(wire, "COMMIT")
    query(wire, "SET qi_select_test.alternate_stream_without_resume=off")

    # Execute reads a BINARY cursor's rows in text, because the cursor has no result formats.
    query(wire, "BEGIN READ ONLY")
    query(wire, "DECLARE cap_binary_execute BINARY NO SCROLL CURSOR FOR " + ORDERED)
    replies = checked(send(wire, execute_named(b"cap_binary_execute", 1), message(b"S")), b"T")
    assert data_rows(replies) == [(b"20",)], replies
    evidence(wire, "test_engine", protocol="text")
    query(wire, "COMMIT")

    # A portal that is read again can be resumed after SAVEPOINT or SET ROLE, and PostgreSQL cannot take over
    # once rows have been sent. A provider that cannot resume there does not get the portal.
    for declared, engine in (("off", "postgresql"), ("on", "test_engine")):
        query(wire, "SET qi_select_test.alternate_subtransaction=" + declared)
        query(wire, "SET qi_select_test.alternate_role_changed=" + declared)
        query(wire, "BEGIN READ ONLY")
        query(wire, "DECLARE cap_resume NO SCROLL CURSOR FOR " + ORDERED)
        fetch(wire, "FETCH 1 FROM cap_resume", b"20")
        evidence(wire, engine, **({"reason": "capability"} if engine == "postgresql" else {}))
        query(wire, "SAVEPOINT cap_resume_savepoint")
        fetch(wire, "FETCH 1 FROM cap_resume", b"30")
        query(wire, "SET LOCAL ROLE cap_cursor_reader")
        fetch(wire, "FETCH 1 FROM cap_resume", b"10")
        query(wire, "COMMIT")

    # The query of a value-per-call SQL function runs outside any portal, and each FETCH of the outer cursor
    # resumes it. It follows the same rule as a portal.
    for declared, decision in (("off", b"engine=postgresql reason=capability"),
                               ("on", b"engine=test_engine reason=selected")):
        query(wire, "SET qi_select_test.alternate_subtransaction=" + declared)
        query(wire, "SET qi_select_test.alternate_role_changed=" + declared)
        query(wire, "BEGIN READ ONLY")
        query(wire, "DECLARE cap_resumed_call NO SCROLL CURSOR FOR SELECT cap_values_srf()")
        query(wire, "SET LOCAL client_min_messages=debug1")
        replies = query(wire, "FETCH 1 FROM cap_resumed_call")
        assert data_rows(replies) == [(b"20",)], replies
        nested = [payload for kind, payload in replies if kind == b"N" and b"pg_qi nested SELECT " in payload]
        assert len(nested) == 1 and decision in nested[0], nested
        query(wire, "SAVEPOINT cap_resumed_call_savepoint")
        fetch(wire, "FETCH 1 FROM cap_resumed_call", b"30")
        query(wire, "SET LOCAL ROLE cap_cursor_reader")
        fetch(wire, "FETCH 1 FROM cap_resumed_call", b"10")
        query(wire, "COMMIT")

    # WHERE CURRENT OF can reach a cursor in a writable transaction, and ROLLBACK TO can make a transaction
    # writable again, so a first run inside a savepoint counts too. WHERE CURRENT OF cannot see a provider's
    # rows, so such a cursor stays native whatever the provider declares.
    query(wire, "SET qi_select_test.allow_read_write=on")
    for begin, savepoint in (("BEGIN READ WRITE", False), ("BEGIN READ ONLY", True)):
        for positioned in ("off", "on"):
            query(wire, "SET qi_select_test.alternate_positioned=" + positioned)
            query(wire, begin)
            if savepoint:
                query(wire, "SAVEPOINT cap_savepoint")
            query(wire, "DECLARE cap_positioned NO SCROLL CURSOR FOR " + ORDERED)
            fetch(wire, "FETCH 1 FROM cap_positioned", b"20")
            evidence(wire, "postgresql", reason="context", proposals="0")
            query(wire, "COMMIT")
    query(wire, "SET qi_select_test.alternate_positioned=off")
    query(wire, "SET qi_select_test.allow_read_write=off")

    query(wire, "SET qi_select_test.alternate_no_result_binary=on")
    fetch(wire, "SELECT 42", b"42")
    evidence(wire, "test_engine", protocol="text")
    assert data_rows(checked(typed_read(wire, b"SELECT 42", [], 1), b"I")) == [
        (struct.pack("!i", 42),)
    ]
    evidence(wire, "postgresql", protocol="binary", reason="transport")

    query(wire, "BEGIN READ ONLY")
    query(wire, "DECLARE cap_format NO SCROLL CURSOR FOR " + ORDERED)
    fetch(wire, "FETCH 1 FROM cap_format", b"20")
    evidence(wire, "postgresql", protocol="text", reason="transport")
    query(wire, "COMMIT")

    query(wire, "BEGIN READ ONLY")
    parse = message(b"P", b"format_stmt\0" + ORDERED.encode() + b"\0" + struct.pack("!H", 0))
    bind = message(b"B", b"mixed_cursor\0format_stmt\0" + struct.pack("!HHHH", 0, 0, 1, 1))
    sync = message(b"S")
    checked(send(wire, parse, bind, sync), b"T")
    fetch(wire, "FETCH 1 FROM mixed_cursor", b"20")
    evidence(wire, "postgresql", invocation="cursor", protocol="text", reason="transport")
    replies = checked(send(wire, execute_named(b"mixed_cursor", 0), sync), b"T")
    assert data_rows(replies) == [(struct.pack("!i", 30),), (struct.pack("!i", 10),)]
    query(wire, "COMMIT")

    query(wire, "SET default_transaction_read_only=off")
    query(wire, "SET plan_cache_mode=force_generic_plan")
    query(wire, "SET pg_qi.routing_mode=off")
    query(wire, "PREPARE cap_volatile AS SELECT nextval('cap_sequence')::int")
    query(wire, "PREPARE cap_values AS SELECT a FROM (VALUES ((random() >= 0)::int, 1), (2, 2)) x(a,b) ORDER BY b")
    first = int(one_value(wire, "EXECUTE cap_volatile"))
    fetch(wire, "EXECUTE cap_values", b"1", b"2")
    query(wire, "SET pg_qi.routing_mode=qualified")
    assert int(one_value(wire, "EXECUTE cap_volatile")) == first + 1
    evidence(wire, "postgresql", reason="volatile")
    fetch(wire, "EXECUTE cap_values", b"1", b"2")
    evidence(wire, "postgresql", reason="volatile")

print("Independent provider selection, junk layout, binary, cursor rewind and holdable FETCH verified")
