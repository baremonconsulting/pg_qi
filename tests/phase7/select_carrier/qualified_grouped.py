#!/usr/bin/env python3
"""Compare the grouped family with actual qualified receipts on a private server."""

import struct
import sys

from grouped_subject import GROUPED_DESCRIPTOR, grouped_select
from protocol import assert_error, checked, connect, data_rows, one_value, query, row_description, send, sql, typed_read
from qualified_protocol import expect_failure, receipt


def evidence(wire, engine, before):
    raw = receipt(wire)
    if engine is None and raw.startswith(b"not_observed;"):
        assert raw.endswith(b"engine=postgresql"), raw
        return {b"engine": b"postgresql"}
    assert raw != before and raw.startswith(b"sequence="), (before, raw)
    facts = dict(item.split(b"=", 1) for item in raw.split(b";"))
    if engine is None:
        # An empty input can become an unproved empty-result operator.
        engine = facts[b"engine"].decode()
        assert engine in ("postgresql", "duckdb"), raw
    assert facts[b"engine"] == engine.encode(), raw
    assert facts[b"provider_scans"] == (b"1" if engine == "duckdb" else b"0"), raw
    if engine == "duckdb":
        assert all(facts[gate] == b"pass" for gate in (b"eligible", b"safe", b"beneficial")), raw
        assert facts[b"delivery"] == b"materialized" and facts[b"protocol"] == b"text", raw
    return facts


def compare(wire, statement, *, bind=None, engine="duckdb", state=b"I", exact_descriptor=False):
    outcomes = []
    for lane in ("off", "qualified"):
        query(wire, "SET pg_qi.routing_mode=" + lane)
        before = receipt(wire) if lane == "qualified" else None
        replies = (send(wire, sql(statement)) if bind is None else
                   typed_read(wire, statement.encode(), bind, 0))
        checked(replies, state)
        outcomes.append((row_description(replies), data_rows(replies)))
        if lane == "qualified":
            facts = evidence(wire, engine, before)
            if facts[b"engine"] == b"duckdb":
                assert facts[b"invocation"] == (b"simple" if bind is None else b"custom_bind"), facts
    assert outcomes[0] == outcomes[1], (statement, outcomes)
    if exact_descriptor:
        assert outcomes[0][0] == GROUPED_DESCRIPTOR, outcomes[0][0]
    return outcomes[0][1]


def setup(wire):
    query(wire, "CREATE TABLE grouped_heap(id bigint, bucket smallint, amount smallint, "
                "aa smallint, ab smallint, ac smallint, ad smallint, ae smallint, af smallint, ag smallint)")
    query(wire, """INSERT INTO grouped_heap VALUES
      (1, NULL, 7, 1, 1, 1, NULL, 1, 1, 1),
      (2, NULL, 7, 1, 1, 1, NULL, 1, 1, 1),
      (3, NULL, NULL, NULL, 2, 1, 1, 1, 1, 1),
      (4, 0, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL),
      (5, 0, NULL, 1, 1, 1, 1, 1, 1, 1),
      (6, 1, -32768, 2, 2, 2, 2, 2, 2, 2),
      (7, 1, 32767, 2, 2, 2, 2, 2, 2, 2)""")
    query(wire, """INSERT INTO grouped_heap
      SELECT i, CASE WHEN i <= 70007 THEN 2 ELSE 3 END,
             CASE WHEN i <= 70007 THEN 32767 ELSE -32768 END,
             i % 17, i % 19, i % 23, i % 29, i % 31, i % 37, i % 41
      FROM generate_series(8, 140007) AS i""")
    query(wire, "VACUUM (FREEZE, ANALYZE) grouped_heap")


def main(socket):
    with connect(socket) as wire:
        setup(wire)
        for setting in ("work_mem='4MB'", "jit=off", "enable_presorted_aggregate=off",
                        "max_parallel_workers_per_gather=0", "plan_cache_mode=force_custom_plan",
                        "default_transaction_read_only=on", "duckdb.force_execution=off"):
            query(wire, "SET " + setting)
        statement = grouped_select("BIGINT '1'")
        rows = compare(wire, statement, exact_descriptor=True)
        assert [row[0] for row in rows] == [None, b"0", b"1", b"2", b"3"], rows
        assert rows[0][1:5] == (b"3", b"2", b"2", b"2") and rows[0][-1] == b"14", rows
        assert rows[1][1:3] == (b"2", b"0") and rows[1][-1] is None, rows
        assert rows[2][-1] == b"-1", rows
        assert rows[3][-1] == str(70000 * 32767).encode(), rows
        assert rows[4][-1] == str(-70000 * 32768).encode(), rows
        for form, value in ((1, struct.pack("!q", 1)), (0, b"1")):
            assert compare(wire, grouped_select("$1"), bind=[(20, form, value)], exact_descriptor=True) == rows
        assert compare(wire, grouped_select("BIGINT '999999'"), engine=None, exact_descriptor=True) == []
        assert compare(wire, grouped_select("$1"), bind=[(20, 1, None)], engine=None, exact_descriptor=True) == []

        # These queries have valid native results but fail the grouped proof.
        for unsupported in (
            statement.replace("sum(amount)", "sum(amount::integer)"),
            statement.replace("sum(amount)", "sum(DISTINCT amount)"),
            statement.replace("count(aa)", "count(DISTINCT aa)"),
            statement.replace("GROUP BY bucket", "GROUP BY bucket HAVING count(*) > 0"),
            statement.replace("GROUP BY bucket", "GROUP BY GROUPING SETS ((bucket), ())") + ", grouping(bucket)",
            statement.replace("GROUP BY bucket", "GROUP BY bucket, aa") + ", aa ASC NULLS FIRST",
            statement.replace("ORDER BY bucket ASC NULLS FIRST", "ORDER BY total, bucket ASC NULLS FIRST"),
            statement.replace("sum(amount)", "sum(amount) FILTER (WHERE amount IS NOT NULL)"),
            statement.replace("FROM grouped_heap", "FROM (SELECT * FROM grouped_heap) AS subquery"),
            statement.replace("FROM grouped_heap", "FROM grouped_heap JOIN (SELECT 1 AS marker) AS joined ON true"),
        ):
            compare(wire, unsupported, engine="postgresql")

        # The same read-only repeatable-read snapshot remains visible after a concurrent commit.
        query(wire, "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
        assert compare(wire, statement, state=b"T", exact_descriptor=True) == rows
        with connect(socket) as writer:
            query(writer, "UPDATE grouped_heap SET amount = 11 WHERE id = 1")
        assert compare(wire, statement, state=b"T", exact_descriptor=True) == rows
        checked(send(wire, sql("COMMIT")), b"I")
        changed = compare(wire, statement, exact_descriptor=True)
        assert changed[0][-1] == b"18" and changed[1:] == rows[1:], changed

        # Unsupported execution errors must retain the native SQLSTATE and abort state.
        invalid = statement.replace("sum(amount)", "sum(1 / (id - id))")
        for lane in ("off", "qualified"):
            query(wire, "SET pg_qi.routing_mode=" + lane)
            checked(send(wire, sql("BEGIN READ ONLY")), b"T")
            assert_error(send(wire, sql(invalid)), b"22012", b"E")
            checked(send(wire, sql("ROLLBACK")), b"I")
            if lane == "qualified":
                expect_failure(wire, b"22012")
                failure = dict(item.split(b"=", 1) for item in receipt(wire).split(b";")[1:])
                assert failure[b"reason"] in (b"semantics", b"native_executor"), failure
            assert_error(typed_read(wire, grouped_select("$1").encode(), [(20, 0, b"invalid")], 0), b"22P02")
        # STOP/restore, including release of the completed materialised result.
        query(wire, "SET pg_qi.routing_mode=off")
        explain = data_rows(query(wire, "EXPLAIN (ANALYZE, COSTS OFF, TIMING OFF) " + statement))
        assert all(b"Custom Scan" not in line[0] and b"DuckDB" not in line[0] for line in explain)
        assert data_rows(query(wire, statement)) == changed
        assert compare(wire, statement, exact_descriptor=True) == changed
        print("PASS grouped COUNT/SUM: actual scans, rows, NULLs, duplicates, int64 sums, typed Bind, refusals, snapshot, SQLSTATE and STOP/restore")


if __name__ == "__main__":
    main(sys.argv[1])
