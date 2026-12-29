"""Verify that backends exit cleanly whatever happened to their private DuckDB instance.

Each iteration opens a new backend and runs one read twice. In replace mode both reads are qualified. The first
runs with a DuckDB budget one MiB below the server's, so the provider starts a private instance for that budget.
The second read restores the budget, which replaces that instance within the session. In constant mode both
reads use the server's budget, so the instance is created and then reused.

Native mode runs the replace sequence with routing off. Both reads must keep PostgreSQL's plan and run without a
provider. In every second pair of native iterations the backend then switches routing to qualified and reads once
more. The provider must report the class of a new private instance, so the reads with routing off neither created
an instance nor started pg_duckdb's shared one.

A sentinel connection stays open for the whole run. If any backend ends abnormally, even after its client has gone,
the postmaster ends the sentinel as well, and the server log records the signal.

Usage: qualified_instance_exit.py SOCKET_DIRECTORY ITERATIONS {replace,constant,native} [SERVER_LOG]
Exit status: 0 when every backend exited cleanly, 3 when one ended abnormally.
"""

import sys
import time
from pathlib import Path

from tests.phase7.select_carrier.protocol import connect, data_rows, one_value, query
from tests.phase7.select_carrier.qualified_timings import configure, evidence, read
from tools.phase7.qib06 import run

ABNORMAL_EXIT = 3
LOG_SIGNATURES = ("terminated by signal", "corrupted")
MODES = ("replace", "constant", "native")
# LocalReadStartup::PRIVATE_NEW in providers/pg_duckdb/patches/0047, within attestation pg_duckdb.local_select.35.
NEW_PRIVATE_INSTANCE = "2"


def outcome(row):
    return {key: row[key] for key in ("types", "row_count", "rows_sha256", "sqlstate", "transaction")}


def execution_class(receipt):
    # The provider's execution class is the last axis of the workload, as in QiBenefitWorkloadAxis.
    return receipt["workload"].rsplit(",", 1)[-1]


def native_plan(wire, kind, family="triple"):
    if kind == "analytic_literal":
        statement = run.analytic_literal(run.control_threshold(family), family)
    else:
        inputs = str(run.control_threshold(family)) if family == "grouped" else f"{run.SMOKE_THRESHOLD}, {run.AMOUNT}"
        statement = f"EXECUTE analytic_bind({inputs})"
    return [row[0] for row in data_rows(query(wire, "EXPLAIN (COSTS OFF) " + statement))]


def session(socket, kind, mode, probe=False, family="triple"):
    with connect(socket, timeout=120) as wire:
        configure(wire, "off" if mode == "native" else "qualified", False)
        pid = int(one_value(wire, "SELECT pg_backend_pid()"))
        budget = int(one_value(wire, "SHOW duckdb.max_memory").removesuffix(b"MB"))
        assert budget > 1, budget
        if mode != "constant":
            query(wire, f"SET duckdb.max_memory = {budget - 1}")
        first = outcome(read(wire, kind, family))
        if mode != "constant":
            query(wire, f"SET duckdb.max_memory = {budget}")
        second = outcome(run.perform(wire, [kind, run.control_threshold(family)], family))
        receipt = evidence(wire)
        assert first == second and first["sqlstate"] == "00000", (kind, first, second)
        if mode == "native":
            assert receipt.get("engine") != "duckdb" and int(receipt.get("provider_scans", "0")) == 0, (kind, receipt)
            plan = native_plan(wire, kind, family)
            assert plan and not any(b"Custom Scan" in line for line in plan), (kind, plan)
            if not probe:
                return pid
            query(wire, "SET pg_qi.routing_mode=qualified")
            third = outcome(run.perform(wire, [kind, run.control_threshold(family)], family))
            receipt = evidence(wire)
            assert third == first, (kind, first, third)
            assert execution_class(receipt) == NEW_PRIVATE_INSTANCE, (kind, receipt)
    assert receipt.get("engine") == "duckdb" and int(receipt.get("provider_scans", "0")) > 0, (kind, receipt)
    return pid


def wait_for_exit(pid, timeout=60):
    deadline = time.monotonic() + timeout
    while Path(f"/proc/{pid}").exists():
        assert time.monotonic() < deadline, f"backend {pid} did not exit"
        time.sleep(0.05)


def logged_signatures(log):
    if log is None:
        return []
    text = Path(log).read_text(errors="replace")
    return [signature for signature in LOG_SIGNATURES if signature in text]


def sentinel_alive(sentinel, sentinel_pid):
    try:
        return one_value(sentinel, "SELECT pg_backend_pid()") == sentinel_pid
    except Exception:
        return False


def main(socket, iterations, mode, log=None, family="triple"):
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    result = None
    try:
        with connect(socket, timeout=120) as sentinel:
            sentinel_pid = one_value(sentinel, "SELECT pg_backend_pid()")
            for iteration in range(1, iterations + 1):
                kind = "analytic_literal" if iteration % 2 else "analytic_bind"
                probe = mode == "native" and (iteration - 1) // 2 % 2 == 1
                label = f"{kind}, qualified probe" if probe else kind
                pid = failure = None
                try:
                    pid = session(socket, kind, mode, probe, family)
                    wait_for_exit(pid)
                except Exception as error:
                    failure = error
                # The postmaster ends the other backends as soon as it has reaped one that ended abnormally.
                time.sleep(0.2)
                alive = sentinel_alive(sentinel, sentinel_pid)
                found = logged_signatures(log)
                if not alive or found:
                    print(f"{mode}: backend {pid} ({label}) ended abnormally in iteration {iteration};"
                          f" sentinel alive={alive}, server log {found}, error {failure!r}", flush=True)
                    result = ABNORMAL_EXIT
                    break
                if failure is not None:
                    raise failure
                print(f"{mode}: iteration {iteration}, backend {pid} ({label}) exited cleanly", flush=True)
    except OSError:
        # Closing the sentinel fails once the postmaster has ended it.
        if result is None:
            raise
    if result is None:
        print(f"{mode}: all {iterations} backends exited cleanly", flush=True)
        result = 0
    return result


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3], sys.argv[4] if len(sys.argv) > 4 else None,
                  sys.argv[5] if len(sys.argv) > 5 else "triple"))
