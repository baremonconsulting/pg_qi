#!/usr/bin/env python3
"""Verify cancellation and STOP on the isolated pilot installation."""

import concurrent.futures
import hashlib
import json
import math
import struct
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from tests.phase7.select_carrier.protocol import batch, checked, connect, data_rows, message, one_value, query, send, sql

from . import report, run
from .report import stop_verdict


def receipt(wire):
    observed = one_value(wire, "SHOW pg_qi.qualified_evidence").decode()
    return report.receipt_fields(observed)


def sqlstate(replies):
    for kind, body in replies:
        if kind == b"E":
            return next(part[1:].decode() for part in body.split(b"\0") if part.startswith(b"C"))
    return "00000"


def configure(wire, mode):
    for setting in run.SETTINGS:
        query(wire, "SET " + setting)
    query(wire, "SET pg_qi.routing_mode=" + mode)
    query(wire, "SET duckdb.force_execution=off")


@contextmanager
def control_client(socket):
    with connect(socket) as wire:
        pid = int(one_value(wire, "SELECT pg_backend_pid()"))
        yield wire, pid
    deadline = time.monotonic() + 2
    while Path(f"/proc/{pid}").exists():
        if time.monotonic() >= deadline:
            raise RuntimeError(f"control backend {pid} did not exit")
        time.sleep(.005)


def cancelled_read(socket, log, family="triple"):
    statement = run.analytic_literal(run.control_threshold(family), family)
    with control_client(socket) as (wire, target), log.open("rb") as witness:
        configure(wire, "qualified")
        query(wire, "SET duckdb.log_pg_explain=on")
        query(wire, "SET log_min_messages=notice")
        prefix = f"[{target}]".encode()
        witness.seek(0, 2)
        wire.write(sql(statement))
        wire.flush()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            def receive():
                replies = batch(wire)
                return time.monotonic_ns(), replies

            future = executor.submit(receive)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                if any(prefix in line and b"(PGDuckDB/PostgresTableReader)" in line for line in witness.readlines()):
                    break
                if future.done():
                    return {"status": "NOT_RUN", "reason": "read completed without a delegated scan witness"}
                time.sleep(.002)
            else:
                return {"status": "NOT_RUN", "reason": "no delegated scan witness"}
            with control_client(socket) as (observer, _):
                started = time.monotonic_ns()
                sent = one_value(observer, f"SELECT pg_cancel_backend({target})") == b"t"
                try:
                    finish, replies = future.result(timeout=1)
                except (TimeoutError, EOFError) as error:
                    return {"status": "FAIL", "sent": sent, "delegated_scan": True,
                            "reason": f"no terminal response within the bound ({type(error).__name__})"}
            state = sqlstate(replies)
            elapsed = (finish - started) / 1e6
            recovered = one_value(wire, "SELECT 1") == b"1"
            correct = sent and elapsed >= 0 and state == "57014" and recovered
            return {"status": "PASS" if correct else "FAIL", "elapsed_ms": elapsed,
                    "sent": sent, "sqlstate": state, "session_recovered": recovered, "delegated_scan": True}


def backend_writes(pid):
    fields = dict(line.split(":", 1) for line in Path(f"/proc/{pid}/io").read_text().splitlines())
    return int(fields["wchar"])


def stop_and_restore(socket, before, checksums, expected_seal=None, family="triple"):
    seals = {}
    threshold = run.control_threshold(family)
    literal = run.analytic_literal(threshold, family)
    bound, oids = run.query_specs(family)["analytic_bind"]
    with control_client(socket) as (wire, pid):
        configure(wire, "qualified")
        start_writes = backend_writes(pid)
        rows = data_rows(query(wire, literal))
        literal_writes = backend_writes(pid) - start_writes
        initial = receipt(wire)
        if expected_seal is not None:
            seals["initial"] = one_value(wire, "SHOW qi_select_test.data_seal").decode()
        if initial.get("engine") != "duckdb" or initial.get("provider_scans") != "1":
            return {"status": "NOT_RUN", "reason": "qualified control did not select DuckDB", "receipt": initial}
    with control_client(socket) as (wire, pid):
        configure(wire, "qualified")
        query(wire, "BEGIN READ ONLY")
        parameters = struct.pack("!H", len(oids)) + b"".join(struct.pack("!I", oid) for oid in oids)
        parse = message(b"P", b"stop_sample\0" + bound.encode() + b"\0" + parameters)
        if family == "grouped":
            values = struct.pack("!HHHIqH", 1, 1, 1, 8, threshold, 0)
        else:
            numeric = run.AMOUNT.encode()
            values = struct.pack("!HHHHIqI", 2, 1, 0, 2, 8, threshold, len(numeric)) + numeric + struct.pack("!H", 0)
        bind = message(b"B", b"pending\0stop_sample\0" + values)
        execute = message(b"E", b"pending\0" + struct.pack("!I", 0))
        start_writes = backend_writes(pid)
        assert data_rows(checked(send(wire, parse, bind, execute, message(b"S")), b"T")) == rows
        bind_writes = backend_writes(pid) - start_writes
        portal = receipt(wire)
        awaiting = message(b"B", b"awaiting\0stop_sample\0" + values)
        checked(send(wire, awaiting, message(b"S")), b"T")
        awaiting_bind = one_value(wire, "SHOW pg_qi.qualified_evidence") == b"pending"
        query(wire, "SET pg_qi.routing_mode=off")
        assert one_value(wire, "SHOW pg_qi.routing_mode") == b"off"
        started = time.monotonic_ns()
        checked(send(wire, message(b"C", b"Ppending\0"), message(b"C", b"Pawaiting\0"), message(b"S")), b"T")
        query(wire, "COMMIT")
        stopped_plan = data_rows(query(wire, "EXPLAIN (COSTS OFF) " + literal))
        assert any(b"Seq Scan" in item[0] for item in stopped_plan)
        assert all(b"Custom Scan" not in item[0] for item in stopped_plan)
        assert data_rows(query(wire, literal)) == rows
        types = "bigint" if family == "grouped" else "bigint, numeric"
        inputs = str(threshold) if family == "grouped" else f"{threshold}, {run.AMOUNT}"
        query(wire, f"PREPARE qib_stop_check({types}) AS " + bound)
        assert data_rows(query(wire, f"EXECUTE qib_stop_check({inputs})")) == rows
        if expected_seal is not None:
            seals["stopped"] = one_value(wire, "SHOW qi_select_test.data_seal").decode()
    with control_client(socket) as (wire, _):
        assert one_value(wire, "SHOW pg_qi.routing_mode") == b"off"
        configure(wire, "qualified")
        assert one_value(wire, "SELECT 1") == b"1"
        native_restore = receipt(wire)
        assert data_rows(query(wire, literal)) == rows
        restored = receipt(wire)
        if expected_seal is not None:
            seals["restored"] = one_value(wire, "SHOW qi_select_test.data_seal").decode()
    intact = before == run.command("sha256sum", *checksums)
    elapsed = (time.monotonic_ns() - started) / 1e9
    observation = {"elapsed_seconds": elapsed, "accepted_portal": report.one_scan(portal), "portal_closed": True,
                   "awaiting_bind": awaiting_bind, "stack_identity_matches": intact,
                   "native_restore": native_restore, "restored": restored,
                   "all_writes_during_isolated_qualified_read": {"literal": literal_writes, "bind": bind_writes},
                   "initial_receipt": initial, "portal_receipt": portal}
    if expected_seal is not None:
        observation["data_seal"] = seals
    return {"status": stop_verdict(observation, expected_seal), **observation}


def source_spill_evidence(prefix):
    build = prefix.parent
    version = run.command(prefix / "bin/pg_config", "--version").split()[1]
    source = build / "upstream" / f"pg_duckdb-{version.split('.')[0]}"
    dependency = dict(line.split("=", 1) for line in (build / "dependency-source-manifest.txt").read_text().splitlines()
                      if "=" in line)
    tree = run.command("git", "-C", source, "rev-parse", "HEAD^{tree}")
    changed = run.command("git", "-C", source, "status", "--porcelain", "--untracked-files=no")
    cpp = run.command("git", "-C", source, "show", "HEAD:src/pgduckdb_local_read.cpp")
    declarations = ("config.options.use_temporary_directory = false;",
                    "const auto directory = buffers.GetTemporaryDirectory();",
                    "uint64 spill_bytes = 0;",
                    "if (!directory.empty() && !local_read_spill_blocked)")
    return {
        "provider_tree": tree, "recorded_provider_tree": dependency["pg_duckdb_patch_tree"],
        "source_sha256": hashlib.sha256((cpp + "\n").encode()).hexdigest(),
        "source_markers": {marker: [i for i, line in enumerate(cpp.splitlines(), 1) if marker in line]
                           for marker in declarations},
        "provider_tree_matches": tree == dependency["pg_duckdb_patch_tree"] and not changed,
        "verified": tree == dependency["pg_duckdb_patch_tree"] and not changed and all(s in cpp for s in declarations),
    }


def attempt(operation, *args):
    try:
        return operation(*args)
    except AssertionError as error:
        return {"status": "FAIL", "reason": f"protocol check failed: {error}"}
    except Exception as error:
        return {"status": "NOT_RUN", "reason": f"{type(error).__name__}: {error}"}


def collect(pilot, prefix, site, logs):
    bin_dir = prefix / "bin"
    lib = run.command(bin_dir / "pg_config", "--pkglibdir")
    log = logs / f"controls-{uuid.uuid4().hex[:8]}.log"
    checksums = [bin_dir / "postgres", *(Path(lib) / component for component in ("pg_qi.so", "pg_duckdb.so", "libduckdb.so")),
                 site, site.parent / "calibration.json"]
    expected_seal = json.loads((site.parent / "calibration.json").read_text()).get("data_seal_sha256")
    if expected_seal is not None:
        checksums.append(site.parent / "seal-binding.json")
    before = run.command("sha256sum", *checksums)
    family = run.site_family(site)
    with run.server(pilot, prefix, site, "qualified", 1, log) as (socket, _):
        run.prepare_cache(run.relation_paths(pilot, family), "warm")
        stop = attempt(stop_and_restore, socket, before, checksums, expected_seal, family)
        cancellations = [attempt(cancelled_read, socket, log, family) for _ in range(12)]
    times = sorted(row["elapsed_ms"] for row in cancellations if "elapsed_ms" in row)
    p95 = times[math.ceil(.95 * len(times)) - 1] if times else None
    spill = source_spill_evidence(prefix)
    result = {"stop_restore": stop["status"], "stop": stop,
              "cancellation_p95_ms": p95, "cancellations": cancellations,
              "spill_source": spill, "spill_isolation_verified": spill["verified"]}
    result["cancellation"] = report.cancellation_status(result)
    return result
