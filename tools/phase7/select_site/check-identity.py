"""Exercise expiry and exact affinity on a private grouped measured-site backend."""

import hashlib
import json
import os
import sys
from pathlib import Path

from grouped_subject import GROUPED_DESCRIPTOR, grouped_select
from measurement_plan import GROUPED_CONTROL_VALUE
from protocol import checked, connect, data_rows, message, one_value, query, row_description, send, sql
from seal_binding import binding_family, read_binding


SETTINGS = ("default_transaction_read_only=on", "work_mem='4MB'", "jit=off",
            "enable_presorted_aggregate=off", "max_parallel_workers_per_gather=0",
            "plan_cache_mode=force_custom_plan", "duckdb.force_execution=off")
SUBJECT = grouped_select(f"BIGINT '{GROUPED_CONTROL_VALUE}'")


def read(wire):
    result = checked(send(wire, sql(SUBJECT)), b"I")
    assert row_description(result) == GROUPED_DESCRIPTOR
    rows = [payload for kind, payload in result if kind == b"D"]
    commands = [payload for kind, payload in result if kind == b"C"]
    assert 1 <= len(rows) <= 65537 and commands == [f"SELECT {len(rows)}\0".encode()]
    digest = hashlib.sha256()
    for row in rows:
        assert len(data_rows([(b"D", row)])[0]) == len(GROUPED_DESCRIPTOR)
        digest.update(message(b"D", row))
    scans = sum(kind == b"N" and b"(PGDuckDB/PostgresTableReader)" in payload for kind, payload in result)
    return {"row_count": len(rows), "rows_sha256": digest.hexdigest(), "sqlstate": "00000", "transaction": "I",
            "command_tag": commands[0][:-1].decode()}, scans


def receipt(wire):
    return one_value(wire, "SHOW pg_qi.qualified_evidence").decode()


def selected(wire, reference):
    before = receipt(wire)
    result, scans = read(wire)
    assert result == reference and scans == 1, (result, scans)
    after = receipt(wire)
    assert before != after and after.startswith("sequence="), (before, after)
    facts = dict(part.split("=", 1) for part in after.split(";"))
    assert (facts["engine"], facts["reason"], facts["provider_scans"], facts["delivery"]) == (
        "duckdb", "selected", "1", "materialized"), facts
    return {"receipt": after, "provider_scan_notices": scans}


def refused(wire, reference, reason):
    before = receipt(wire)
    result, scans = read(wire)
    assert result == reference and scans == 0, (result, scans)
    raw = receipt(wire)
    plan = None
    if reason == "calibration" and raw == "not_observed;reason=uncalibrated;engine=postgresql":
        plan = data_rows(query(wire, "EXPLAIN (COSTS OFF) " + SUBJECT))
        assert all(b"Custom Scan" not in line[0] and b"DuckDB" not in line[0] for line in plan), plan
    else:
        assert raw != before and raw.startswith("sequence="), (before, raw)
        facts = dict(part.split("=", 1) for part in raw.split(";"))
        assert (facts["engine"], facts["reason"], facts["proposals"], facts["provider_scans"]) == (
            "postgresql", reason, "0", "0"), facts
    return {"receipt": raw, "provider_scan_notices": scans,
            **({"native_plan": [line[0].decode() for line in plan]} if plan is not None else {})}


def alternate_mask(pid, original):
    # Prefer a different mask of the same size where the test host permits it.
    # A smaller mask with at least two CPUs also leaves spare capacity for one client.
    subset = set(sorted(original)[:-1])
    assert subset, original
    for cpu in range(os.cpu_count() or 0):
        if cpu in original:
            continue
        attempted = subset | {cpu}
        try:
            os.sched_setaffinity(pid, attempted)
        except OSError:
            continue
        if os.sched_getaffinity(pid) == attempted:
            return attempted
    os.sched_setaffinity(pid, subset)
    assert os.sched_getaffinity(pid) == subset
    return subset


def main(socket, phase, mask, output):
    binding = read_binding(Path(__file__).resolve().parent)
    assert binding_family(binding) == "grouped"
    with connect(socket, timeout=120) as wire:
        for setting in SETTINGS:
            query(wire, "SET " + setting)
        pid = int(one_value(wire, "SELECT pg_backend_pid()"))
        assert os.sched_getaffinity(pid) == mask, (os.sched_getaffinity(pid), mask)
        query(wire, "SET duckdb.log_pg_explain=on")
        query(wire, "SET client_min_messages=notice")
        query(wire, "SET pg_qi.routing_mode=off")
        reference, scans = read(wire)
        assert scans == 0
        seal = one_value(wire, "SHOW qi_select_test.data_seal").decode()
        assert seal == ("unavailable" if phase == "expired" else binding["binding_sha256"])
        query(wire, "SET pg_qi.routing_mode=qualified")
        evidence = {"phase": phase, "cpu_affinity": sorted(mask), "result": reference, "data_seal": seal,
                    "descriptor": [[name.decode(), oid, typmod, fmt]
                                   for name, oid, typmod, fmt in GROUPED_DESCRIPTOR]}
        if phase == "expired":
            evidence["receipt"] = refused(wire, reference, "calibration")
        else:
            evidence["receipt"] = selected(wire, reference)
            if phase == "valid-before":
                try:
                    other = alternate_mask(pid, mask)
                    evidence["different_affinity"] = sorted(other)
                    evidence["affinity_refusal"] = refused(wire, reference, "site_scope" if len(other) > 1 else "capacity")
                finally:
                    os.sched_setaffinity(pid, mask)
                assert os.sched_getaffinity(pid) == mask
                evidence["restored_affinity"] = sorted(os.sched_getaffinity(pid))
                evidence["affinity_restored"] = selected(wire, reference)
    Path(output).write_text(json.dumps(evidence, indent=2) + "\n")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], set(map(int, sys.argv[3].split(","))), sys.argv[4])
