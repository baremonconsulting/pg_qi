#!/usr/bin/env python3
"""Exercise the actual private provider's cooperative time policy on the test site."""

import argparse
import hashlib
import json
import math
import random
import statistics
import struct
import time
from pathlib import Path

from protocol import assert_error, checked, connect, data_rows, one_value, query, send, sql
from qualified_protocol import expect_failure, receipt


SUBJECT = "SELECT count(*) FROM cap_left"
CAPACITY = ("SELECT count(DISTINCT a), count(DISTINCT b), count(DISTINCT c), count(DISTINCT d)"
            " FROM cap_capacity_input")
DELAY_MS = 1800
FIXTURE_BUDGET_NS = 1_600_000_000
OBSERVED_OVERSHOOT_LIMIT_NS = 500_000_000


def fields(raw):
    return dict(part.split("=", 1) for part in raw.decode().split(";"))


def evidence(wire, engine, reason, scans=None):
    result = fields(receipt(wire))
    assert result["engine"] == engine and result["reason"] == reason, result
    if scans is not None:
        assert int(result["provider_scans"]) == scans, result
    if reason in {"selected", "time_completion", "resource_completion"}:
        assert all(result[key] == "pass" for key in ("eligible", "safe", "beneficial")), result
    return result


def result_messages(replies):
    return [(kind, body) for kind, body in replies if kind in (b"T", b"D", b"C", b"Z")]


def expect_statement_timeout(wire):
    replies = send(wire, sql(SUBJECT))
    assert_error(replies, b"57014")
    error, = [payload for kind, payload in replies if kind == b"E"]
    assert b"Mcanceling statement due to statement timeout\0" in error, error
    expect_failure(wire, b"57014")


def configure(wire, mode="qualified"):
    for setting in ("default_transaction_read_only=on", "statement_timeout=0",
                    "pg_qi.measure_select_stages=on", "duckdb.force_execution=off"):
        query(wire, "SET " + setting)
    major = int(one_value(wire, "SHOW server_version_num")) // 10000
    if major >= 17:
        query(wire, "SET transaction_timeout=0")
    query(wire, "SET pg_qi.routing_mode=" + mode)
    return major


def functional(socket):
    with connect(socket, timeout=30) as wire:
        major = configure(wire, "off")
        expected = result_messages(query(wire, SUBJECT))
        query(wire, "SET pg_qi.routing_mode=qualified")
        assert result_messages(query(wire, SUBJECT)) == expected
        evidence(wire, "duckdb", "selected", 1)
        query(wire, "SET qi_select_test.budget_pre_vote_ms=1200")
        assert result_messages(query(wire, SUBJECT)) == expected
        evidence(wire, "postgresql", "provider_budget", 0)
        query(wire, "RESET qi_select_test.budget_pre_vote_ms")

        assert one_value(wire, "SHOW statement_timeout") == b"0"
        if major >= 17:
            assert one_value(wire, "SHOW transaction_timeout") == b"0"
        query(wire, f"SET qi_select_test.budget_delay_ms={DELAY_MS}")
        assert result_messages(query(wire, SUBJECT)) == expected
        evidence(wire, "postgresql", "time_completion", 1)
        assert one_value(wire, "SHOW qi_select_test.budget_delay_seen") == b"on"
        query(wire, "SET qi_select_test.fail_candidate_cleanup=on")
        assert_error(send(wire, sql(SUBJECT)), b"XX002")
        expect_failure(wire, b"XX002")
        query(wire, "RESET qi_select_test.fail_candidate_cleanup")
        query(wire, "RESET qi_select_test.budget_delay_ms")
        assert result_messages(query(wire, SUBJECT)) == expected
        evidence(wire, "duckdb", "selected", 1)

        # A missing capability cannot be used even with a matching test calibration.
        query(wire, "SET qi_select_test.hide_duckdb_registration=on")
        query(wire, "SET qi_select_test.alternate_provider=on")
        query(wire, "SET qi_select_test.alternate_values=on")
        for fault in ("missing", "short_tail", "duplicate"):
            query(wire, "SET qi_select_test.alternate_budget_fault=" + fault)
            assert one_value(wire, "SELECT 7") == b"7"
            evidence(wire, "postgresql", "budget_contract", 0)
        query(wire, "RESET qi_select_test.alternate_budget_fault")
        assert one_value(wire, "SELECT 7") == b"7"
        evidence(wire, "test_engine", "selected", 0)

    # Insufficient time must veto even the site reservation. A smaller fitted
    # window can use a real active deadline if its entire reserve still fits.
    with connect(socket, timeout=30) as wire:
        configure(wire)
        assert one_value(wire, "SHOW qi_select_test.budget_reserve_calls") == b"0"
        query(wire, "SET statement_timeout='1s'")
        assert result_messages(query(wire, SUBJECT)) == expected
        evidence(wire, "postgresql", "deadline", 0)
        assert one_value(wire, "SHOW qi_select_test.budget_reserve_calls") == b"0"
        query(wire, "SET qi_select_test.short_budget_window=on")
        query(wire, "SET statement_timeout='4s'")
        assert result_messages(query(wire, SUBJECT)) == expected
        evidence(wire, "duckdb", "selected", 1)
        assert one_value(wire, "SHOW qi_select_test.budget_reserve_calls") == b"1"
        assert one_value(wire, "SHOW statement_timeout") == b"4s"
        if major >= 17:
            query(wire, "SET transaction_timeout='1s'")
            assert result_messages(query(wire, SUBJECT)) == expected
            evidence(wire, "postgresql", "deadline", 0)
            assert one_value(wire, "SHOW qi_select_test.budget_reserve_calls") == b"1"
            assert one_value(wire, "SHOW statement_timeout") == b"4s"
            assert one_value(wire, "SHOW transaction_timeout") == b"1s"
            # With a larger configured transaction timeout, PostgreSQL activates
            # the statement timer too. Spend transaction time in earlier commands.
            query(wire, "SET transaction_timeout='6s'")
            query(wire, "BEGIN READ ONLY")
            query(wire, "SELECT pg_sleep(2)")
            query(wire, "SELECT pg_sleep(2)")
            assert result_messages(query(wire, SUBJECT)) == expected[:-1] + [(b"Z", b"T")]
            evidence(wire, "postgresql", "deadline", 0)
            assert one_value(wire, "SHOW qi_select_test.budget_reserve_calls") == b"1"
            query(wire, "ROLLBACK")

    # The first provider declines before the shortened preparation deadline,
    # then its audit takes the remaining time. No later provider can restart it.
    with connect(socket, timeout=30) as wire:
        configure(wire)
        query(wire, "SET qi_select_test.short_budget_window=on")
        query(wire, "SET qi_select_test.alternate_provider=on")
        query(wire, "SET log_min_messages=debug1")
        query(wire, "SET statement_timeout='3s'")
        query(wire, "SET qi_select_test.budget_between_proposals_ms=650")
        assert result_messages(query(wire, SUBJECT)) == expected
        assert evidence(wire, "postgresql", "provider_budget", 0)["proposals"] == "1"
        assert one_value(wire, "SHOW qi_select_test.budget_reserve_calls") == b"1"
        assert one_value(wire, "SHOW qi_select_test.budget_between_proposals_seen") == b"on"

    # An approved provider can still decline without any scan. Its longer
    # private-attempt budget must not become the next provider's prep budget.
    with connect(socket, timeout=30) as wire:
        configure(wire)
        query(wire, "SET qi_select_test.alternate_provider=on")
        query(wire, "SET qi_select_test.alternate_values=on")
        query(wire, "SET qi_select_test.alternate_post_vote_refusal_ms=1100")
        assert one_value(wire, "SELECT 7") == b"7"
        assert one_value(wire, "SHOW qi_select_test.alternate_post_vote_refusal_seen") == b"on"
        assert evidence(wire, "postgresql", "provider_budget", 0)["proposals"] == "1"
        assert one_value(wire, "SHOW qi_select_test.budget_reserve_calls") == b"1"

    # A materialisation that times out must retain the original RR snapshot and
    # release the capacity slot before the original transaction ends.
    with connect(socket, timeout=30) as wire:
        configure(wire, "off")
        query(wire, "SET qi_select_test.shared_capacity=on")
        query(wire, "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
        subject = "SELECT count(*) FROM cap_budget_snapshot"
        snapshot = result_messages(query(wire, subject))
        assert data_rows(snapshot) == [(b"2",)]
        with connect(socket) as writer:
            query(writer, "INSERT INTO cap_budget_snapshot VALUES (30)")
        query(wire, "SET LOCAL pg_qi.routing_mode=qualified")
        query(wire, f"SET LOCAL qi_select_test.budget_delay_ms={DELAY_MS}")
        assert result_messages(query(wire, subject)) == snapshot
        evidence(wire, "postgresql", "time_completion", 1)
        with connect(socket, timeout=30) as other:
            configure(other)
            query(other, "SET qi_select_test.shared_capacity=on")
            assert one_value(other, subject) == b"3"
            evidence(other, "duckdb", "selected", 1)
        query(wire, "ROLLBACK")
        query(wire, "SET pg_qi.routing_mode=qualified")
        assert one_value(wire, subject) == b"3"
        evidence(wire, "duckdb", "selected", 1)

    with connect(socket, timeout=30) as wire:
        configure(wire)
        query(wire, "SET qi_select_test.short_budget_window=on")
        query(wire, "SET qi_select_test.budget_delay_ms=4500")
        query(wire, "SET statement_timeout='4s'")
        expect_statement_timeout(wire)
        assert one_value(wire, "SHOW qi_select_test.budget_delay_interrupt_seen") == b"on"
        # A real interrupt that initiated cleanup keeps its PostgreSQL
        # error even when the private scan's cleanup also fails.
        query(wire, "SET qi_select_test.fail_candidate_cleanup=on")
        expect_statement_timeout(wire)
        assert one_value(wire, "SHOW qi_select_test.budget_delay_interrupt_seen") == b"on"
        assert one_value(wire, "SHOW qi_select_test.cleanup_fault_seen") == b"on"

        # A separate controlled case exhausts the private budget first, then
        # delivers the real timeout while the error-producing teardown waits.
        query(wire, "SET qi_select_test.budget_delay_ms=1800")
        query(wire, "SET qi_select_test.budget_cleanup_delay_ms=3000")
        expect_statement_timeout(wire)
        assert one_value(wire, "SHOW qi_select_test.budget_delay_interrupt_seen") == b"off"
        assert one_value(wire, "SHOW qi_select_test.budget_cleanup_started_without_interrupt") == b"on"
        assert one_value(wire, "SHOW qi_select_test.budget_cleanup_interrupt_seen") == b"on"
        query(wire, "RESET qi_select_test.budget_cleanup_delay_ms")
        query(wire, "RESET qi_select_test.fail_candidate_cleanup")
        query(wire, "RESET statement_timeout")
        query(wire, "RESET qi_select_test.budget_delay_ms")
        query(wire, "RESET qi_select_test.short_budget_window")
        assert result_messages(query(wire, SUBJECT)) == expected
        evidence(wire, "duckdb", "selected", 1)
        query(wire, f"SET qi_select_test.budget_delay_ms={DELAY_MS}")
        query(wire, "SET qi_select_test.cancel_scan=on")
        assert_error(send(wire, sql(SUBJECT)), b"57014")
        expect_failure(wire, b"57014")

    # On PG17+, a real transaction timeout is fatal even if the private
    # budget also expires while the provider holds interrupts.
    if major >= 17:
        with connect(socket, timeout=30) as wire:
            configure(wire)
            query(wire, "SET qi_select_test.shared_capacity=on")
            fatal_pid = int(one_value(wire, "SELECT pg_backend_pid()"))
            query(wire, "SET qi_select_test.short_budget_window=on")
            query(wire, "SET qi_select_test.budget_delay_ms=4500")
            query(wire, "SET transaction_timeout='4s'")
            query(wire, "BEGIN READ ONLY")
            wire.write(sql(SUBJECT))
            wire.flush()
            errors = []
            while True:
                header = wire.read(5)
                if not header:
                    break
                assert len(header) == 5
                kind, length = struct.unpack("!cI", header)
                body = wire.read(length - 4)
                assert len(body) == length - 4 and kind not in (b"D", b"Z")
                if kind == b"E":
                    errors.append(body)
            assert len(errors) == 1 and b"C25P04\0" in errors[0], errors
    with connect(socket, timeout=30) as wire:
        configure(wire, "off")
        if major >= 17:
            end = time.monotonic() + 5
            while one_value(wire, f"SELECT count(*) FROM pg_stat_activity WHERE pid={fatal_pid}") != b"0":
                assert time.monotonic() < end, "transaction-timeout backend did not exit"
                time.sleep(0.05)
        query(wire, "SET pg_qi.routing_mode=qualified")
        query(wire, "SET qi_select_test.shared_capacity=on")
        assert result_messages(query(wire, SUBJECT)) == expected
        evidence(wire, "duckdb", "selected", 1)
    return {"pre_vote_expiry": "PASS", "private_time_completion": "PASS",
            "cleanup_error": "XX002", "budget_capability": "PASS", "snapshot_and_capacity": "PASS",
            "deadline_arithmetic_and_reserve": "PASS", "cross_provider_expiry": "PASS",
            "interrupt_with_cleanup_error": "57014", "interrupt_during_budget_cleanup": "57014",
            "statement_timeout": "57014", "cancel": "57014",
            "transaction_timeout": "25P04" if major >= 17 else "NOT_RUN_PG16"}


def timed_read(socket, mode, scenario):
    with connect(socket, timeout=45) as wire:
        major = configure(wire, mode)
        query(wire, "SET duckdb.max_memory=" + ("8" if scenario == "resource" else "768"))
        start = time.monotonic_ns()
        if mode == "qualified" and scenario == "slow":
            query(wire, f"SET qi_select_test.budget_delay_ms={DELAY_MS}")
            start = time.monotonic_ns()
        replies = checked(send(wire, sql(CAPACITY)), b"I")
        elapsed = time.monotonic_ns() - start
        assert data_rows(replies) == [(b"150000",) * 4], replies
        stages = fields(one_value(wire, "SHOW pg_qi.select_stage_timings"))
        boundary = fields(one_value(wire, "SHOW pg_qi.select_budget_timings"))
        assert boundary["version"] == "1" and boundary["sqlstate"] == stages["sqlstate"] == "00000"
        assert boundary["run"] == stages["run"] and boundary["receipt_sequence"] == stages["receipt_sequence"]
        route = int(boundary["route_ns"])
        after_route = int(boundary["after_route_ns"])
        assert route + after_route == int(stages["run_ns"]) <= elapsed
        decision = None
        if mode == "qualified":
            expected_reason = {"normal": "selected", "slow": "time_completion",
                               "resource": "resource_completion"}[scenario]
            decision = evidence(wire, "duckdb" if scenario == "normal" else "postgresql",
                                expected_reason, 1)
            assert decision["sequence"] == boundary["receipt_sequence"]
        else:
            assert boundary["receipt_sequence"] == "0"
        if mode == "qualified" and scenario == "slow":
            assert one_value(wire, "SHOW qi_select_test.budget_delay_seen") == b"on"
            assert route <= FIXTURE_BUDGET_NS + OBSERVED_OVERSHOOT_LIMIT_NS, boundary
        signature = hashlib.sha256(b"".join(kind + body for kind, body in result_messages(replies))).hexdigest()
        return {"mode": mode, "scenario": scenario, "client_ns": elapsed, "route_ns": route,
                "after_route_ns": after_route, "result_sha256": signature, "receipt": decision,
                "stages": stages, "boundary": boundary, "postgres_major": major}


def distribution(values):
    ordered = sorted(values)
    return {"n": len(ordered), "p50": statistics.median(ordered),
            "p95": ordered[math.ceil(0.95 * len(ordered)) - 1],
            "p99": ordered[math.ceil(0.99 * len(ordered)) - 1], "max": ordered[-1]}


def measure(socket, pairs):
    rng = random.Random(105)
    rows = []
    summary = {}
    for scenario in ("normal", "slow", "resource"):
        samples = []
        for index in range(pairs):
            modes = ["off", "qualified"]
            rng.shuffle(modes)
            pair = {mode: timed_read(socket, mode, scenario) for mode in modes}
            assert pair["off"]["result_sha256"] == pair["qualified"]["result_sha256"]
            for mode in modes:
                rows.append(dict(pair[mode], pair=index))
            samples.append(pair)
        summary[scenario] = {
            "native_client_ns": distribution([p["off"]["client_ns"] for p in samples]),
            "qualified_client_ns": distribution([p["qualified"]["client_ns"] for p in samples]),
            "qualified_route_ns": distribution([p["qualified"]["route_ns"] for p in samples]),
            "qualified_after_route_ns": distribution([p["qualified"]["after_route_ns"] for p in samples]),
            "paired_completion_ratio": distribution([p["qualified"]["client_ns"] / p["off"]["client_ns"]
                                                       for p in samples]),
        }
    return {"schema": "pg_qi.provider_budget_lab.v1", "fixture": "synthetic lab, production router/provider",
            "pairs_per_scenario": pairs, "random_seed": 105, "delay_ms": DELAY_MS,
            "fixture_budget_ns": FIXTURE_BUDGET_NS, "observed_overshoot_limit_ns": OBSERVED_OVERSHOOT_LIMIT_NS,
            "samples": rows, "summary": summary}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("socket", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--pairs", type=int, default=0)
    args = parser.parse_args()
    assert 0 <= args.pairs <= 100
    result = {"functional": functional(args.socket)}
    if args.pairs:
        result["measurement"] = measure(args.socket, args.pairs)
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps({"functional": result["functional"],
                      "measurement": result.get("measurement", {}).get("summary")}, indent=2))


if __name__ == "__main__":
    main()
