"""Exercise the actual fitted site's seal on disposable copies of its heap."""

import concurrent.futures
import json
import struct
import sys
import time
from pathlib import Path

from tests.phase7.select_carrier.measured_stats_confidence import (
    begin_reader, compare, mod_count, native_count, wait_published, wait_single,
)
from tests.phase7.select_carrier.protocol import assert_error, connect, one_value, query, send, sql
from tests.phase7.select_carrier.qualified_reuse import outcome
from tests.phase7.select_carrier.qualified_timings import configure, evidence, read
from tools.phase7.qib06 import report, run


UNCALIBRATED = "not_observed;reason=uncalibrated;engine=postgresql"


def current_seal(wire):
    return one_value(wire, "SHOW qi_select_test.data_seal").decode()


def same_results(wire, kind, family):
    adopted = outcome(read(wire, kind, family))
    raw = one_value(wire, "SHOW pg_qi.qualified_evidence").decode()
    receipt = report.receipt_fields(raw)
    query(wire, "SET pg_qi.routing_mode=off")
    native = outcome(run.perform(wire, [kind, run.control_threshold(family)], family))
    assert adopted == native and adopted["sqlstate"] == "00000", (adopted, native)
    return {"result": adopted, "native_result": native, "receipt": receipt,
            **({"uncalibrated_receipt": raw} if family == "grouped" and raw == UNCALIBRATED else {})}


def positive(socket, seal, family):
    records = {}
    for kind in ("analytic_literal", "analytic_bind"):
        with connect(socket, timeout=120) as wire:
            configure(wire, "qualified", False)
            wait_single(wire)
            assert current_seal(wire) == seal
            record = same_results(wire, kind, family)
            receipt = record["receipt"]
            assert (receipt["engine"], receipt["provider_scans"], receipt["reason"]) == (
                "duckdb", "1", "selected"), record
            assert receipt["eligible"] == receipt["safe"] == receipt["beneficial"] == "pass", record
            records[kind] = record
    return records


def refuse(record, statistics=True):
    receipt = record["receipt"]
    if not statistics and record.get("uncalibrated_receipt") == UNCALIBRATED:
        assert receipt == {"engine": "postgresql", "reason": "uncalibrated"}, record
        return
    assert receipt["engine"] == "postgresql" and receipt["provider_scans"] == "0", record
    if statistics:
        assert receipt["reason"] == "stats_unconfident", record


def stop_guard(wire):
    query(wire, "SET pg_qi.routing_mode=off")
    stopped = one_value(wire, "SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity "
                        "WHERE backend_type = 'pg_qi measured seal'")
    assert stopped == b"t" and current_seal(wire) == "unavailable"


def blocked_maintenance(wire, family):
    relation = run.analytic_relation(family)
    query(wire, "SET pg_qi.routing_mode=off")
    query(wire, "SET lock_timeout='100ms'")
    operations = {
        "heap_update": f"UPDATE {relation} SET aa=-32768 WHERE id=700000",
        "analyze": f"ANALYZE {relation}",
        "create_index": f"CREATE INDEX sealed_heap_test_idx ON {relation} (id)",
    }
    for statement in operations.values():
        assert_error(send(wire, sql(statement)), b"55P03")
    query(wire, "SET lock_timeout=0")
    assert one_value(wire, "SELECT to_regclass('sealed_heap_test_idx') IS NULL") == b"t"
    return {name: "55P03" for name in operations}


def mutate_data(socket, seal, family):
    relation = run.analytic_relation(family)
    records = {"positive": positive(socket, seal, family)}
    with connect(socket, timeout=120) as writer:
        records["locked_operations"] = blocked_maintenance(writer, family)
        query(writer, "CREATE TABLE seal_unrelated(n integer)")
        query(writer, "INSERT INTO seal_unrelated VALUES (1)")
        assert one_value(writer, "SELECT count(*) FROM seal_unrelated") == b"1"
        assert current_seal(writer) == seal
        records["locked_operations"]["unrelated_write"] = "PASS"

    # The accepted transaction must retain both locks even after the guard
    # has revoked readiness and released its session locks. A second reader
    # later exercises the stale cumulative observations without that lock.
    with connect(socket, timeout=120) as reader:
        begin_reader(reader, "cache")
        wait_single(reader)
        initial = mod_count(reader, family)
        assert initial == 0, initial
        record = compare(reader, "positive_long_reader", initial, family)
        assert (record["receipt"]["engine"], record["receipt"]["provider_scans"],
                record["receipt"]["reason"]) == ("duckdb", "1", "selected"), record
        records["positive_long_reader"] = record
        with connect(socket, timeout=120) as writer:
            stop_guard(writer)
            records["overlap_after_guard_stop"] = blocked_maintenance(writer, family)
        wait_single(reader)
        assert current_seal(reader) == "unavailable"
        records["long_reader_revoked"] = compare(reader, "long_reader_revoked", initial, family)
        refuse(records["long_reader_revoked"])
        query(reader, "ROLLBACK")

    with connect(socket, timeout=120) as reader:
        begin_reader(reader, "cache")
        wait_single(reader)
        initial = mod_count(reader, family)
        assert initial == 0, initial
        assert current_seal(reader) == "unavailable"
        records["guard_stopped"] = compare(reader, "guard_stopped", initial, family)
        refuse(records["guard_stopped"])
        with connect(socket, timeout=120) as writer:
            query(writer, "SET pg_qi.routing_mode=off")
            query(writer, "SET lock_timeout='2s'")
            changed = query(writer, f"UPDATE {relation} SET aa=-32768 WHERE id=700000")
            assert (b"C", b"UPDATE 1\0") in changed, changed
        wait_single(reader)
        assert native_count(reader, f"SELECT count(*) FROM {relation} WHERE id=700000 AND aa=-32768") == 1
        cached = mod_count(reader, family)
        assert cached == initial, cached
        records["cached_after_commit"] = compare(reader, "cached_after_commit", cached, family)
        refuse(records["cached_after_commit"])
        query(reader, "SELECT pg_stat_clear_snapshot()")
        query(reader, "SET LOCAL stats_fetch_consistency=none")
        low = wait_published(reader, 1, family)
        assert low == 1, low
        records["fresh_low_after_commit"] = compare(reader, "fresh_low_after_commit", low, family)
        refuse(records["fresh_low_after_commit"])
        query(reader, "ROLLBACK")
    return records


def mutate_stats(socket, seal, family):
    relation = run.analytic_relation(family)
    records = {"positive": positive(socket, seal, family)}
    with connect(socket, timeout=120) as writer:
        stop_guard(writer)
        query(writer, f"ALTER TABLE {relation} ALTER COLUMN ag SET STATISTICS 200")
        query(writer, f"ANALYZE {relation} (ag)")
        assert current_seal(writer) == "unavailable"
    records["unarmed"] = rejected(socket, family)
    return records


def rejected(socket, family):
    with connect(socket, timeout=120) as wire:
        configure(wire, "qualified", False)
        wait_single(wire)
        assert current_seal(wire) == "unavailable"
        record = same_results(wire, "analytic_literal", family)
        # A changed plan can be refused by an earlier existing eligibility gate.
        refuse(record, statistics=False)
        return record


def different_seal(socket, seal, calibration, family):
    assert seal != calibration["data_seal_sha256"]
    with connect(socket, timeout=120) as wire:
        configure(wire, "qualified", False)
        wait_single(wire)
        assert current_seal(wire) == seal
        record = same_results(wire, "analytic_literal", family)
        refuse(record, statistics=False)
        receipt = record["receipt"]
        # A genuine proof for a different statistical snapshot cannot reuse the
        # old fitted categorical runtime identity, even with the same data.
        assert receipt["reason"] == "stats_unconfident", record
        index = calibration["axes"].index("runtime_identity")
        current = int(receipt["workload"].split(",")[index])
        previous = {window["lower"][index] for window in calibration["windows"].values()}
        assert current not in previous, (current, previous, record)
        record["previous_runtime_identities"] = sorted(previous)
        record["actual_runtime_identity"] = current
        return record


def begin_reservation_control(wire, seal):
    begin_reader(wire, "cache")
    wait_single(wire)
    assert current_seal(wire) == seal
    query(wire, "SET LOCAL application_name='pg_qi_seal_reservation_control'")


def wait_reservation_control(log, marker, pending):
    deadline = time.monotonic() + 10
    while marker not in log.read_text():
        assert not pending.done() and time.monotonic() < deadline, "reservation never reached the control"
        time.sleep(0.01)


def reservation_error(socket, seal, family):
    with connect(socket, timeout=120) as wire:
        begin_reservation_control(wire, seal)
        failed = run.perform(wire, ["analytic_literal", run.control_threshold(family)], family)
        assert (failed["sqlstate"], failed["transaction"], failed["row_count"]) == ("57014", "E", 0), failed
        query(wire, "ROLLBACK")
        capacity = one_value(wire, "SHOW qi_select_test.capacity").decode()
        assert capacity == "free", capacity
        begin_reader(wire, "cache")
        recovery = compare(wire, "after_reservation_error", mod_count(wire, family), family)
        receipt = recovery["receipt"]
        assert (receipt["engine"], receipt["provider_scans"], receipt["reason"]) == ("duckdb", "1", "selected"), recovery
        query(wire, "ROLLBACK")
        assert one_value(wire, "SHOW qi_select_test.capacity") == b"free"
        return {"error": {key: failed[key] for key in ("sqlstate", "transaction", "row_count")},
                "capacity_after_rollback": capacity, "same_backend_recovery": recovery}


def reservation_terminated(socket, seal, log, family):
    with connect(socket, timeout=120) as reader:
        begin_reservation_control(reader, seal)
        pid = int(one_value(reader, "SELECT pg_backend_pid()"))
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(run.perform, reader, ["analytic_literal", run.control_threshold(family)], family)
            wait_reservation_control(log, "measured seal reservation control: waiting for backend termination", pending)
            with connect(socket, timeout=120) as controller:
                query(controller, "SET pg_qi.routing_mode=off")
                assert one_value(controller, f"SELECT pg_terminate_backend({pid}, 5000)") == b"t"
                capacity = one_value(controller, "SHOW qi_select_test.capacity").decode()
                assert capacity == "free" and current_seal(controller) == seal
            try:
                pending.result(timeout=120)
            except (struct.error, EOFError, ConnectionError):
                pass
            else:
                raise AssertionError("the controlled backend did not terminate")
    return {"terminated": True, "capacity_after_exit": capacity, "seal_after_exit": seal,
            "recovery": positive(socket, seal, family)}


def reservation_revoked(socket, seal, log, family):
    with connect(socket, timeout=120) as reader:
        begin_reservation_control(reader, seal)
        request = ["analytic_literal", run.control_threshold(family)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(run.perform, reader, request, family)
            wait_reservation_control(log, "measured seal reservation control: waiting for revocation", pending)
            with connect(socket, timeout=120) as writer:
                stop_guard(writer)
                locked = blocked_maintenance(writer, family)
            result = outcome(pending.result(timeout=120))
        receipt = evidence(reader)
        assert current_seal(reader) == "unavailable"
        capacity = one_value(reader, "SHOW qi_select_test.capacity").decode()
        assert capacity == "free", capacity
        wait_single(reader)
        query(reader, "SET LOCAL pg_qi.routing_mode=off")
        native = outcome(run.perform(reader, request, family))
        assert result == native and result["sqlstate"] == "00000", (result, native)
        record = {"result": result, "native_result": native, "receipt": receipt,
                  "capacity_after_refusal": capacity, "locked_after_revocation": locked}
        refuse(record)
        query(reader, "ROLLBACK")
        return record


def main(socket, action, binding, calibration, log=None):
    manifest = json.loads(binding.read_text())
    seal = manifest["binding_sha256"]
    family = manifest.get("family", "triple")
    assert family == json.loads(calibration.read_text()).get("family", "triple")
    if action == "data":
        result = mutate_data(socket, seal, family)
    elif action == "statistics":
        result = mutate_stats(socket, seal, family)
    elif action == "rejected":
        result = rejected(socket, family)
    elif action == "different-seal":
        result = different_seal(socket, seal, json.loads(calibration.read_text()), family)
    elif action == "reservation-error":
        result = reservation_error(socket, seal, family)
    elif action == "reservation-terminated":
        result = reservation_terminated(socket, seal, log, family)
    elif action == "reservation-revoked":
        result = reservation_revoked(socket, seal, log, family)
    else:
        raise ValueError(f"unknown measured seal check {action}")
    print(json.dumps(result, indent=2, sort_keys=True), flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4]),
         Path(sys.argv[5]) if len(sys.argv) > 5 else None)
