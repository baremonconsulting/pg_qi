#!/usr/bin/env python3
"""Exercise completion feedback with actual successful DuckDB executions."""

import argparse
import hashlib
import json
import struct
import time
from pathlib import Path

from protocol import assert_error, checked, connect, data_rows, message, one_value, query, send, sql
from qualified_budget import configure, fields, result_messages
from qualified_protocol import SUBJECT as PORTAL_SUBJECT, bind_named, execute_named, expect_failure, receipt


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
            assert (row["receipt"]["engine"], int(row["receipt"]["provider_scans"])) == (engine, scans), row
            assert reason is None or row["receipt"]["reason"] == reason, row
            if reason in ("selected", "time_completion"):
                assert all(row["receipt"][gate] == "pass" for gate in ("eligible", "safe", "beneficial")), row
            if reason == "selected":
                assert row["receipt"]["delivery"] == "materialized", row
            if reason in ("slow_recent", "slow_requalification", "slow_state_full", "slow_clock_invalid"):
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

        # A separate partially read portal holds the site's capacity. It has
        # no completed-run sample, and the full native capacity refusals do not count.
        with connect(socket, timeout=30) as holder:
            configure(holder)
            query(holder, "SET qi_select_test.shared_capacity=on")
            query(wire, "SET qi_select_test.shared_capacity=on")
            query(holder, "BEGIN READ ONLY")
            parse = message(b"P", b"overlap\0" + PORTAL_SUBJECT + b"\0" + struct.pack("!HII", 2, 20, 1700))
            replies = checked(send(holder, parse, bind_named(b"feedback-held"),
                                   execute_named(b"feedback-held", 1), message(b"S")), b"T")
            assert data_rows(replies) and any(kind == b"s" for kind, _ in replies)
            assert fields(receipt(holder))["engine"] == "duckdb"
            for i in range(2):
                record.read(wire, f"capacity-refusal-{i}", SUBJECT, expected,
                            "postgresql", "capacity", 0)
            query(holder, "COMMIT")
        query(wire, "RESET qi_select_test.shared_capacity")
        selected(record, wire, "after-capacity", expected)

        # Slower private work inside the accepted budget is distinct from a
        # completed overrun. Both actual provider runs remain selected.
        query(wire, "SET qi_select_test.budget_delay_ms=300")
        for i in range(2):
            row = selected(record, wire, f"sub-budget-slow-provider-{i}", expected)
            assert int(row["stage"]["provider_ns"]) >= 300_000_000
            assert int(row["stage"]["run_ns"]) < BOUND_NS
        query(wire, "RESET qi_select_test.budget_delay_ms")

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
        query(wire, "SET qi_select_test.cancel_scan=on")
        assert_error(send(wire, sql(SUBJECT)), b"57014")
        expect_failure(wire, b"57014")
        query(wire, "RESET qi_select_test.cancel_scan")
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

        unrelated = selected(record, wire, "unrelated-plan", other, subject=OTHER)
        assert identity(unrelated["receipt"]) != identity(second["receipt"])
        query(wire, "SET qi_select_test.short_budget_window=on")
        changed = selected(record, wire, "unrelated-window-evidence", expected)
        assert identity(changed["receipt"]) == identity(second["receipt"])
        query(wire, "RESET qi_select_test.short_budget_window")
        refused(record, wire, "original-window-still-suppressed", expected)
        with connect(socket, timeout=30) as second_backend:
            configure(second_backend)
            selected(record, second_backend, "other-backend-initial", expected)
            reused = selected(record, second_backend, "other-backend-reused", expected)
            assert identity(reused["receipt"]) == identity(second["receipt"])
        refused(record, wire, "original-backend-still-suppressed", expected)

        sleep_until(triggered + COOLDOWN_SECONDS + 0.2)
        selected(record, wire, "healthy-probe-1", expected)
        probe_at = time.monotonic()
        refused(record, wire, "single-probe-does-not-reopen", expected)
        sleep_until(probe_at + COOLDOWN_SECONDS + 0.2)
        query(wire, f"SET qi_select_test.budget_delay_ms={DELAY_MS}")
        failed = record.read(wire, "failed-recovery-probe", SUBJECT, expected,
                             "postgresql", "time_completion", 1)[1]
        probe_at = time.monotonic()
        assert identity(failed["receipt"]) == identity(second["receipt"])
        query(wire, "RESET qi_select_test.budget_delay_ms")
        # A provider may initialise a new instance after a refused materialization.
        selected(record, wire, "recovery-other-warm", other, subject=OTHER)
        refused(record, wire, "failed-probe-still-suppressed", expected)
        sleep_until(probe_at + COOLDOWN_SECONDS + 0.2)
        selected(record, wire, "healthy-probe-after-failure-1", expected)
        probe_at = time.monotonic()
        refused(record, wire, "failed-probe-cleared-credit", expected)
        sleep_until(probe_at + COOLDOWN_SECONDS + 0.2)
        selected(record, wire, "healthy-probe-after-failure-2", expected)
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

    # This separate synthetic provider legitimately declines after an approved
    # vote without initializing scans. The subsequent provider search must not
    # discard the recovery trial's terminal cooldown or credit.
    with connect(socket, timeout=30) as wire:
        configure(wire, "off")
        subject = "SELECT 7"
        expected, _ = record.read(wire, "alternate-native", subject)
        configure(wire)
        query(wire, "SET qi_select_test.alternate_provider=on")
        query(wire, "SET qi_select_test.alternate_values=on")
        record.read(wire, "alternate-warm", subject, expected, "test_engine", "selected", 0)
        delay(wire, DELAY_MS)
        for i in range(2):
            record.read(wire, f"alternate-slow-{i}", subject, expected, "test_engine", "selected", 0, slow=True)
        triggered = time.monotonic()
        refused(record, wire, "alternate-suppressed", expected, subject=subject)
        delay(wire, 0)
        sleep_until(triggered + COOLDOWN_SECONDS + 0.2)
        query(wire, "SET qi_select_test.alternate_post_vote_refusal_ms=800")
        probe_start = time.monotonic()
        declined = record.read(wire, "alternate-nonterminal-probe", subject, expected, "postgresql", None, 0)[1]
        probe_end = time.monotonic()
        assert one_value(wire, "SHOW qi_select_test.alternate_post_vote_refusal_seen") == b"on"
        assert int(declined["receipt"]["proposals"]) > 1, declined
        query(wire, "RESET qi_select_test.alternate_post_vote_refusal_ms")
        sleep_until(probe_start + COOLDOWN_SECONDS + 0.2)
        refused(record, wire, "alternate-renews-after-refusal", expected, subject=subject)
        sleep_until(probe_end + COOLDOWN_SECONDS + 0.2)
        record.read(wire, "alternate-next-probe", subject, expected, "test_engine", "selected", 0)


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
