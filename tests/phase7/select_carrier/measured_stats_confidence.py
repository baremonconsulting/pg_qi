"""Exercise the reference site with cached, delayed and fresh cumulative stats.

The site has synthetic collecting windows here. Receipts prove actual routing,
not measured benefit. All sessions belong to an isolated ordinary heap fixture.
"""

import json
import os
import sys
import time
from pathlib import Path

from tests.phase7.select_carrier.protocol import checked, connect, one_value, query, send, sql
from tests.phase7.select_carrier.qualified_timings import configure, evidence
from tools.phase7.qib06 import run


def mod_count(wire, family="triple"):
    relation = run.analytic_relation(family)
    return int(one_value(wire, f"SELECT pg_stat_get_mod_since_analyze('{relation}'::regclass)"))


def connections(wire):
    return int(one_value(wire, "SHOW qi_select_test.connections"))


def wait_single(wire):
    deadline = time.monotonic() + 10
    while connections(wire) != 1:
        assert time.monotonic() < deadline, "writer did not disconnect"
        time.sleep(0.01)


def wait_published(wire, count, family="triple"):
    deadline = time.monotonic() + 10
    while True:
        value = mod_count(wire, family)
        if value >= count:
            return value
        assert time.monotonic() < deadline, ("writer stats did not become visible", value, count)
        time.sleep(0.01)


def begin_reader(wire, consistency):
    configure(wire, "qualified", False)
    checked(query(wire, "BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY"), b"T")
    query(wire, f"SET LOCAL stats_fetch_consistency={consistency}")
    assert one_value(wire, "SHOW transaction_isolation") == b"read committed"
    assert one_value(wire, "SHOW transaction_read_only") == b"on"


def compare(wire, label, count, family="triple"):
    request = ["analytic_literal", run.control_threshold(family)]
    query(wire, "SET LOCAL pg_qi.routing_mode=qualified")
    sample = run.perform(wire, request, family)
    receipt = evidence(wire)
    query(wire, "SET LOCAL pg_qi.routing_mode=off")
    native = run.perform(wire, request, family)
    query(wire, "SET LOCAL pg_qi.routing_mode=qualified")
    fields = ("sqlstate", "transaction", "row_count", "types", "rows_sha256")
    if family == "grouped":
        fields += ("command_tag",)
    assert all(sample[key] == native[key] for key in fields), (label, sample, native)
    assert sample["sqlstate"] == "00000" and sample["transaction"] == "T", sample
    return {"label": label, "mod_since_analyze": count, "connections": connections(wire),
            "available_cpus": len(os.sched_getaffinity(0)),
            "receipt": receipt, "result": {key: sample[key] for key in fields},
            "native_result": {key: native[key] for key in fields}}


def native_count(wire, statement):
    query(wire, "SET LOCAL pg_qi.routing_mode=off")
    result = int(one_value(wire, statement))
    query(wire, "SET LOCAL pg_qi.routing_mode=qualified")
    return result


def cached_case(socket):
    results = []
    with connect(socket, timeout=120) as reader:
        begin_reader(reader, "cache")
        initial = mod_count(reader)
        assert initial == 0, initial
        results.append(compare(reader, "cached_before", initial))
        # Enter a second read-only transaction in the same Simple Query message.
        # PG flushes pending stats at idle outside a transaction or on shutdown;
        # the committed update is visible while the writer's stats remain pending.
        with connect(socket, timeout=120) as writer:
            query(writer, "SET pg_qi.routing_mode=off")
            changed = checked(send(writer, sql("BEGIN; UPDATE comparison_heap SET aa=32767 "
                                                "WHERE id BETWEEN 600000 AND 630000; "
                                                "COMMIT; BEGIN READ ONLY;")), b"T")
            assert (b"C", b"UPDATE 30001\0") in changed, changed
            visible = native_count(reader, "SELECT count(*) FROM comparison_heap "
                                          "WHERE id BETWEEN 600000 AND 630000 AND aa=32767")
            assert visible == 30001, visible
            query(reader, "SET LOCAL stats_fetch_consistency=none")
            query(reader, "SELECT pg_stat_clear_snapshot()")
            delayed = mod_count(reader)
            assert delayed == initial, ("fresh shared count while writer idle in transaction", delayed)
            results.append(compare(reader, "fresh_delayed_two_sessions", delayed))
            query(reader, "SET LOCAL stats_fetch_consistency=cache")
            query(reader, "SELECT pg_stat_clear_snapshot()")
            assert mod_count(reader) == initial
        wait_single(reader)
        cached = mod_count(reader)
        assert cached == initial, cached
        results.append(compare(reader, "cached_after_writer_exit", cached))
        query(reader, "SELECT pg_stat_clear_snapshot()")
        query(reader, "SET LOCAL stats_fetch_consistency=none")
        published = wait_published(reader, 30001)
        assert published >= 30001, published
        results.append(compare(reader, "fresh_after_writer_exit", published))
        checked(query(reader, "ROLLBACK"), b"I")
    return results


def fresh_low_case(socket):
    results = []
    with connect(socket, timeout=120) as writer:
        query(writer, "SET pg_qi.routing_mode=off")
        query(writer, "ANALYZE comparison_heap")
        query(writer, "SELECT pg_stat_force_next_flush()")
    with connect(socket, timeout=120) as reader:
        begin_reader(reader, "none")
        initial = mod_count(reader)
        assert initial == 0, initial
        results.append(compare(reader, "fresh_before", initial))
        with connect(socket, timeout=120) as writer:
            query(writer, "SET pg_qi.routing_mode=off")
            changed = query(writer, "UPDATE comparison_heap SET aa=-32768 WHERE id=700000")
            assert (b"C", b"UPDATE 1\0") in changed, changed
        wait_single(reader)
        query(reader, "SELECT pg_stat_clear_snapshot()")
        low = wait_published(reader, 1)
        # The former site would accept this freshly fetched count, even after a visible change.
        assert low == 1, low
        assert native_count(reader, "SELECT count(*) FROM comparison_heap WHERE id=700000 AND aa=-32768") == 1
        results.append(compare(reader, "fresh_low_after_writer_exit", low))
        checked(query(reader, "ROLLBACK"), b"I")
    return results


def main(socket, output, mode):
    assert len(os.sched_getaffinity(0)) >= 2, "the measured-site test requires spare CPU capacity"
    observations = cached_case(socket) + fresh_low_case(socket)
    Path(output).write_text(json.dumps(observations, indent=2, sort_keys=True) + "\n")
    # The reference site has no independent data/statistics freshness proof.
    # A true receipt requires the separately bound and verified functional fixture.
    for observation in observations:
        receipt = observation["receipt"]
        if mode == "fixture" and observation["label"] == "cached_before":
            assert receipt.get("engine") == "duckdb" and int(receipt["provider_scans"]) == 1, observation
            assert observation["connections"] == 1, observation
            assert receipt["eligible"] == receipt["safe"] == receipt["beneficial"] == "pass", observation
            continue
        # With two allowed CPUs the existing spare-CPU gate precedes statistics
        # confidence during the delayed-publication observation. After the writer
        # leaves, the single-session observations must hit the statistics gate.
        reason = "stats_unconfident"
        if observation["label"] == "fresh_delayed_two_sessions" and observation["available_cpus"] == 2:
            assert observation["connections"] == 2, observation
            reason = "capacity"
        assert (receipt.get("engine") == "postgresql" and
                receipt.get("reason") == reason and
                int(receipt["provider_scans"]) == 0), observation
    print(f"Measured-site stats confidence PASS ({mode}, cached, delayed, fresh zero/low/high, native parity)")


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])
