#!/usr/bin/env python3
"""Exercise completion feedback with actual successful DuckDB executions."""

import argparse
import hashlib
import json
import time
from pathlib import Path

from protocol import assert_error, connect, one_value, query, send, sql
from qualified_budget import configure, fields, result_messages
from qualified_protocol import expect_failure, receipt


SUBJECT = "SELECT count(*) FROM cap_left"
OTHER = "SELECT count(*) FROM cap_right"
BOUND_NS = 1_600_000_000
DELAY_MS = 1800
COOLDOWN_SECONDS = 30


def sleep_until(deadline):
    time.sleep(max(0, deadline - time.monotonic()))


def delay(wire, milliseconds):
    query(wire, f"SET qi_select_test.slow_success_ms={milliseconds}")


def identity(receipt):
    axes = receipt["workload"].split(",")
    return (receipt["provider"], receipt["profile"], receipt["plan"],
            axes[17], axes[18], axes[19], axes[21], receipt["invocation"], receipt["protocol"])


class Evidence:
    def __init__(self, path):
        self.path = path
        self.rows = []
        self.stream = path.with_suffix(".jsonl").open("x")

    def read(self, wire, label, subject, expected=None, engine=None, reason=None,
             scans=None, slow=False, diagnostics=True):
        started = time.perf_counter_ns()
        replies = result_messages(query(wire, subject))
        duration = time.perf_counter_ns() - started
        messages = b"".join(kind + len(body).to_bytes(4, "big") + body for kind, body in replies)
        row = {"label": label, "sql": subject, "client_ns": duration,
               "result_sha256": hashlib.sha256(messages).hexdigest(),
               "messages": [(kind.decode("ascii"), body.hex()) for kind, body in replies]}
        if engine is not None:
            row["receipt"] = fields(receipt(wire))
        if diagnostics:
            row["stage"] = fields(one_value(wire, "SHOW pg_qi.select_stage_timings"))
            row["budget"] = fields(one_value(wire, "SHOW pg_qi.select_budget_timings"))
        self.rows.append(row)
        self.stream.write(json.dumps(row, sort_keys=True) + "\n")
        self.stream.flush()
        if expected is not None:
            assert replies == expected, (label, replies, expected)
        if engine is not None:
            assert (row["receipt"]["engine"], row["receipt"]["reason"],
                    int(row["receipt"]["provider_scans"])) == (engine, reason, scans), row
            if reason in ("selected", "time_completion"):
                assert all(row["receipt"][gate] == "pass" for gate in ("eligible", "safe", "beneficial")), row
            if reason == "selected":
                assert row["receipt"]["delivery"] == "materialized", row
            if reason in ("slow_recent", "slow_requalification", "slow_state_full"):
                assert row["receipt"]["beneficial"] == "veto" and scans == 0, row
        if diagnostics:
            assert row["stage"]["sqlstate"] == "00000", row
            if engine is not None:
                assert row["stage"]["receipt_sequence"] == row["receipt"]["sequence"], row
            if slow:
                # The actual selected route stayed within its pre-output budget.
                assert int(row["budget"]["route_ns"]) < BOUND_NS, row
                assert int(row["stage"]["run_ns"]) > BOUND_NS, row
        if slow:
            assert duration >= DELAY_MS * 1_000_000, row
        return replies, row

    def close(self, status):
        self.stream.close()
        self.path.write_text(json.dumps({"status": status, "samples": self.rows}, indent=2) + "\n")


def selected(record, wire, label, expected, slow=False, diagnostics=True, subject=SUBJECT):
    return record.read(wire, label, subject, expected, "duckdb", "selected", 1,
                       slow=slow, diagnostics=diagnostics)[1]


def refused(record, wire, label, expected, reason="slow_recent", subject=SUBJECT):
    return record.read(wire, label, subject, expected, "postgresql", reason, 0)[1]


def baseline(record, wire):
    configure(wire, "off")
    expected, _ = record.read(wire, "native-baseline", SUBJECT)
    other, _ = record.read(wire, "native-other", OTHER)
    configure(wire)
    selected(record, wire, "initial", expected)
    selected(record, wire, "reused", expected)
    return expected, other


def trigger(record, wire, expected, label):
    delay(wire, DELAY_MS)
    first = selected(record, wire, label + "-slow1", expected, slow=True)
    delay(wire, 0)
    # One isolated good run must not erase the first strike.
    healthy = selected(record, wire, label + "-healthy-between", expected)
    delay(wire, DELAY_MS)
    second = selected(record, wire, label + "-slow2", expected, slow=True)
    last = time.monotonic()
    assert identity(first["receipt"]) == identity(healthy["receipt"]) == identity(second["receipt"])
    blocked = refused(record, wire, label + "-suppressed", expected)
    assert identity(second["receipt"]) == identity(blocked["receipt"]), blocked
    delay(wire, 0)
    return last


def functional(socket, record):
    with connect(socket, timeout=30) as wire:
        expected, other = baseline(record, wire)
        query(wire, "SET pg_qi.routing_mode=off")
        query(wire, f"SET qi_select_test.native_success_ms={DELAY_MS}")
        record.read(wire, "native-slow", SUBJECT, expected)
        query(wire, "RESET qi_select_test.native_success_ms")
        query(wire, "SET pg_qi.routing_mode=qualified")

        # A pre-output cooperative budget refusal is not a slow success.
        query(wire, f"SET qi_select_test.budget_delay_ms={DELAY_MS}")
        for i in range(2):
            record.read(wire, f"private-budget-refusal-{i}", SUBJECT, expected,
                        "postgresql", "time_completion", 1)
        query(wire, "RESET qi_select_test.budget_delay_ms")
        selected(record, wire, "after-budget-refusals", expected)
        selected(record, wire, "warm-after-refusals", expected)

        # A failed run following adoption must not arm a successful strike.
        query(wire, "SET qi_select_test.fail_run=on")
        for _ in range(2):
            assert_error(send(wire, sql(SUBJECT)), b"XX001")
            expect_failure(wire, b"XX001")
        query(wire, "RESET qi_select_test.fail_run")
        selected(record, wire, "after-failed-runs", expected)

        # The second slow success works without the opt-in stage observer.
        delay(wire, DELAY_MS)
        first = selected(record, wire, "slow-with-stages", expected, slow=True)
        delay(wire, 0)
        selected(record, wire, "isolated-healthy", expected)
        query(wire, "SET pg_qi.measure_select_stages=off")
        delay(wire, DELAY_MS)
        second = selected(record, wire, "slow-without-stages", expected, slow=True, diagnostics=False)
        triggered = time.monotonic()
        assert identity(first["receipt"]) == identity(second["receipt"])
        query(wire, "SET pg_qi.measure_select_stages=on")
        blocked = refused(record, wire, "matching-suppression", expected)
        assert identity(second["receipt"]) == identity(blocked["receipt"])
        delay(wire, 0)

        selected(record, wire, "unrelated-plan", other, subject=OTHER)
        query(wire, "SET qi_select_test.short_budget_window=on")
        selected(record, wire, "unrelated-window-evidence", expected)
        query(wire, "RESET qi_select_test.short_budget_window")
        refused(record, wire, "original-window-still-suppressed", expected)
        with connect(socket, timeout=30) as second_backend:
            configure(second_backend)
            selected(record, second_backend, "other-backend-initial", expected)
            selected(record, second_backend, "other-backend-reused", expected)
        refused(record, wire, "original-backend-still-suppressed", expected)

        sleep_until(triggered + COOLDOWN_SECONDS + 0.2)
        selected(record, wire, "healthy-probe-1", expected)
        probe_at = time.monotonic()
        refused(record, wire, "single-probe-does-not-reopen", expected)
        sleep_until(probe_at + COOLDOWN_SECONDS + 0.2)
        selected(record, wire, "healthy-probe-2", expected)
        selected(record, wire, "ordinary-selection-restored", expected)


def extended(socket, record):
    with connect(socket, timeout=30) as wire:
        expected, _ = baseline(record, wire)
        triggered = trigger(record, wire, expected, "persistent")
        for probe in range(4):
            sleep_until(triggered + COOLDOWN_SECONDS + 0.2)
            delay(wire, DELAY_MS)
            selected(record, wire, f"persistent-probe-{probe + 1}", expected, slow=True)
            triggered = time.monotonic()
            refused(record, wire, f"persistent-refusal-{probe + 1}", expected,
                    reason="slow_requalification" if probe == 3 else "slow_recent")
        delay(wire, 0)
        sleep_until(triggered + COOLDOWN_SECONDS + 0.2)
        refused(record, wire, "exhausted-probes-latched", expected, reason="slow_requalification")
        query(wire, "RESET ALL")
        configure(wire)
        selected(record, wire, "documented-backend-reset", expected)

    # Fill the bounded history with distinct, real materialized plan shapes.
    with connect(socket, timeout=30) as wire:
        configure(wire, "off")
        subjects = ["SELECT " + ", ".join(["count(*)"] * n) + " FROM cap_left"
                    for n in range(1, 18)]
        expected = [record.read(wire, f"table-native-{i}", subject)[0]
                    for i, subject in enumerate(subjects)]
        configure(wire)
        selected(record, wire, "table-warm", expected[0], subject=subjects[0])
        keys = set()
        delay(wire, DELAY_MS)
        first_strike = time.monotonic()
        for i in range(16):
            row = selected(record, wire, f"table-strike-{i}", expected[i], slow=True, subject=subjects[i])
            keys.add(identity(row["receipt"]))
        assert len(keys) == 16 and time.monotonic() - first_strike < 60, keys
        delay(wire, 0)
        refused(record, wire, "table-saturated", expected[16], reason="slow_state_full", subject=subjects[16])
        sleep_until(first_strike + 62)
        selected(record, wire, "expired-strike-reclaimed", expected[16], subject=subjects[16])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("socket", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--extended", action="store_true")
    args = parser.parse_args()
    record = Evidence(args.output)
    status = "FAIL"
    try:
        functional(args.socket, record)
        if args.extended:
            extended(args.socket, record)
        status = "PASS"
    finally:
        record.close(status)
    print(json.dumps({"status": status, "samples": len(record.rows), "extended": args.extended}))


if __name__ == "__main__":
    main()
