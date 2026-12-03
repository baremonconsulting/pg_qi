#!/usr/bin/env python3
"""Verify mixed transaction visibility, protocol parity and recovery."""

import json
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tests.phase7.select_carrier.protocol import assert_error, checked, connect, data_rows, one_value, query, send, sql, typed_read
from tools.phase7.qib06.report import receipt_fields
from tools.phase7.qib06.run import describe


SUBJECT = b"SELECT timestamp, value FROM pg_temp.taobench_mixed WHERE id = $1"
INPUTS = [(20, 1, struct.pack("!q", -42))]
WRITE_COUNTS = ("SELECT n_tup_ins || ':' || n_tup_upd FROM pg_stat_xact_user_tables "
                "WHERE relid = 'pg_temp.taobench_mixed'::regclass")


def response(replies, transaction):
    checked(replies, transaction)
    fields, = [describe(body) for kind, body in replies if kind == b"T"]
    rows = [[None if value is None else value.hex() for value in row] for row in data_rows(replies)]
    return {"columns": fields, "rows_hex": rows, "transaction": transaction.decode(), "sqlstate": "00000"}


def read(wire, transaction, mode, evidence):
    literal = SUBJECT.decode().replace("$1", "'-42'::bigint")
    text = response(send(wire, sql(literal)), transaction)
    bound = response(typed_read(wire, SUBJECT, INPUTS, 0), transaction)
    binary = response(typed_read(wire, SUBJECT, INPUTS, 1), transaction)
    assert text == bound, (text, bound)
    assert text["columns"] == [("timestamp", 20, -1, 0), ("value", 1043, 154, 0)], text
    assert binary["columns"] == [("timestamp", 20, -1, 1), ("value", 1043, 154, 1)], binary
    [[timestamp, value]] = text["rows_hex"]
    assert binary["rows_hex"] == [[struct.pack("!q", int(bytes.fromhex(timestamp))).hex(), value]]
    if mode != "postgresql":
        receipt = one_value(wire, "SHOW pg_qi.qualified_evidence").decode()
        fields = receipt_fields(receipt)
        if mode == "qualified":
            assert fields["engine"] == "postgresql" and fields["reason"], receipt
            assert int(fields.get("provider_scans", "0")) == 0, receipt
        else:
            assert receipt == "none", receipt
        evidence.append(receipt)
    return {"text": text, "binary": binary}


def main(socket, mode, output, evidence_output):
    evidence = []
    with connect(socket) as wire:
        if mode != "postgresql":
            query(wire, f"SET pg_qi.routing_mode = {mode}")
            query(wire, "SET duckdb.force_execution = off")
            assert one_value(wire, "SHOW pg_qi.qualified_evidence_version") == b"1"
        query(wire, "CREATE TEMP TABLE taobench_mixed(id bigint PRIMARY KEY, timestamp bigint, value varchar(150))")
        query(wire, "BEGIN")
        query(wire, "INSERT INTO pg_temp.taobench_mixed VALUES (-42, 17, NULL)")
        before = read(wire, b"T", mode, evidence)
        assert before["text"]["rows_hex"] == [["3137", None]]
        counts = [one_value(wire, WRITE_COUNTS).decode()]
        query(wire, "SAVEPOINT controlled_error")
        query(wire, "UPDATE pg_temp.taobench_mixed SET timestamp = 99 WHERE id = -42")
        counts.append(one_value(wire, WRITE_COUNTS).decode())
        assert_error(send(wire, sql("INSERT INTO pg_temp.taobench_mixed VALUES (-42, 20, 'duplicate')")), b"23505", b"E")
        assert_error(send(wire, sql("SELECT 1")), b"25P02", b"E")
        query(wire, "ROLLBACK TO controlled_error")
        recovered = read(wire, b"T", mode, evidence)
        assert recovered == before
        counts.append(one_value(wire, WRITE_COUNTS).decode())
        query(wire, "UPDATE pg_temp.taobench_mixed SET timestamp = 19, value = 'native' WHERE id = -42")
        counts.append(one_value(wire, WRITE_COUNTS).decode())
        # PostgreSQL includes the attempted duplicate insert in these counters.
        assert counts == ["1:0", "1:1", "2:1", "2:2"], counts
        query(wire, "COMMIT")
        committed = read(wire, b"I", mode, evidence)
        assert committed["text"]["rows_hex"] == [["3139", "6e6174697665"]]
    outcome = {"before": before, "after_rollback": recovered, "after_commit": committed, "native_write_counts": counts,
               "errors": [["23505", "E"], ["25P02", "E"]]}
    output.write_text(json.dumps(outcome, sort_keys=True) + "\n")
    evidence_output.write_text(json.dumps(evidence) + "\n")


if __name__ == "__main__":
    main(Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4]))
