"""Verify that measured provider instance states select their own windows."""

import json
import sys
from pathlib import Path

from tests.phase7.select_carrier.protocol import connect, one_value, query
from tests.phase7.select_carrier.qualified_timings import configure, evidence, read
from tools.phase7.qib06 import run


def outcome(row):
    return {key: row[key] for key in ("types", "row_count", "rows_sha256", "sqlstate", "transaction")}


def main(socket, calibration):
    observed = {}
    for kind in ("analytic_literal", "analytic_bind"):
        with connect(socket, timeout=120) as wire:
            configure(wire, "qualified", False)
            first = outcome(read(wire, kind))
            fresh = evidence(wire)
            second = outcome(run.perform(wire, [kind, run.SMOKE_THRESHOLD]))
            reused = evidence(wire)
            budget = int(one_value(wire, "SHOW duckdb.max_memory").removesuffix(b"MB"))
            assert budget > 1
            query(wire, f"SET duckdb.max_memory = {budget - 1}")
            changed = outcome(run.perform(wire, [kind, run.SMOKE_THRESHOLD]))
            refused = evidence(wire)
            query(wire, f"SET duckdb.max_memory = {budget}")
            restored = outcome(run.perform(wire, [kind, run.SMOKE_THRESHOLD]))
            reinitialized = evidence(wire)
            observed[kind] = {"fresh": fresh, "reused": reused, "reinitialized": reinitialized, "changed": refused}
            assert first == second == changed == restored and first["sqlstate"] == "00000", observed

    print(json.dumps(observed, indent=2, sort_keys=True), flush=True)
    for kind, records in observed.items():
        executed = [records[key] for key in ("fresh", "reused", "reinitialized")]
        assert all(record.get("engine") == "duckdb" and int(record["provider_scans"]) > 0
                   and record["eligible"] == record["safe"] == record["beneficial"] == "pass"
                   for record in executed), (kind, records)
        assert len({record["plan"] for record in executed}) == 1, (kind, records)
        assert len({record["profile"] for record in executed}) == 3, (kind, records)
        assert records["changed"].get("engine") == "postgresql" and records["changed"].get("reason"), (kind, records)
        if calibration:
            windows = calibration["windows"]
            names = ["fresh", "reused", "reinitialized"]
            assert [windows[record["profile"]]["instance"] for record in executed] == names, (kind, records)
    print("Qualified instance creation, reuse and reinitialisation verified")


if __name__ == "__main__":
    main(Path(sys.argv[1]), json.loads(Path(sys.argv[2]).read_text()) if len(sys.argv) > 2 else None)
