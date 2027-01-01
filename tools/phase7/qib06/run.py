#!/usr/bin/env python3
"""Replay a frozen pilot corpus on successive isolated PostgreSQL services."""

import argparse
import concurrent.futures
import ctypes
import fcntl
import hashlib
import json
import mmap
import os
import platform
import random
import re
import shutil
import struct
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from tests.phase7.select_carrier import protocol
from tests.phase7.select_carrier.protocol import checked, connect, data_rows, message, one_value, query, send, sql

from . import contract, report, storage
from ..select_site.measurement_plan import (calibration_configuration, calibration_work_mem, observe_configuration,
                                           scope_work_mem, site_configuration, with_work_mem)


PAGE = os.sysconf("SC_PAGE_SIZE")
AMOUNT = "0.99999999999999999999999999999999999999"
SMOKE_THRESHOLD = 580001
AGGREGATES = ", ".join(f"count(DISTINCT {column})" for column in ("aa", "ab", "ac", "ad", "ae", "af", "ag"))
ANALYTIC = f"SELECT {AGGREGATES}, {{amount}} AS amount FROM comparison_heap WHERE id >= "
QUERIES = {
    "object": ("SELECT timestamp, value FROM qib06.objects WHERE id = $1", (20,)),
    "edge": ("SELECT timestamp, value FROM qib06.edges WHERE id1 = $1 AND id2 = $2 AND type = $3", (20, 20, 21)),
    "range": ("""SELECT id1, id2, type FROM qib06.edges
        WHERE (id1, id2, type) > ($1, $2, $3) AND (id1, id2, type) < ($4, $5, $6)
        ORDER BY id1, id2, type LIMIT $7""", (20, 20, 21, 20, 20, 21, 23)),
    "analytic_bind": (ANALYTIC.format(amount="$2") + "$1", (20, 1700)),
}
FORMAT = {20: "!q", 21: "!h", 23: "!i"}
SETTINGS = ("default_transaction_read_only=on", "work_mem='4MB'", "jit=off",
            "enable_presorted_aggregate=off", "max_parallel_workers_per_gather=0",
            "plan_cache_mode=force_custom_plan")


def session_settings(calibration):
    return with_work_mem(SETTINGS, calibration_work_mem(calibration))


def command(*args):
    return subprocess.check_output(args, text=True, stderr=subprocess.STDOUT).strip()


def relation_paths(pilot):
    data = (pilot / "data").resolve()
    files = []
    seen = set()
    expected = {"comparison_heap", "objects", "edges", "objects_pkey", "edges_pkey"}
    for line in (pilot / "relations.tsv").read_text().splitlines():
        relation, location, size = line.split("|")
        if relation not in expected or relation in seen:
            raise ValueError(f"unrecognised pilot relation {relation}")
        seen.add(relation)
        file = (data / location).resolve()
        if not file.is_relative_to(data / "base") or not file.is_file():
            raise ValueError(f"unexpected relation file {location}")
        segments = [file, *sorted(p for p in file.parent.glob(file.name + ".*") if p.suffix[1:].isdigit())]
        if any(not p.resolve().is_relative_to(data / "base") or p.is_symlink() for p in segments):
            raise ValueError(f"external relation segment for {location}")
        if sum(p.stat().st_size for p in segments) != int(size):
            raise ValueError(f"relation size changed for {location}")
        files.extend(segments)
    if seen != expected:
        raise ValueError("the prepared fixture is missing pilot relations")
    return files


def resident(files):
    total = available = 0
    libc = ctypes.CDLL(None, use_errno=True)
    for file in files:
        with file.open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            if not size:
                continue
            pages = (size + PAGE - 1) // PAGE
            vector = (ctypes.c_ubyte * pages)()
            with mmap.mmap(stream.fileno(), size, access=mmap.ACCESS_COPY) as mapping:
                address = ctypes.addressof(ctypes.c_ubyte.from_buffer(mapping))
                if libc.mincore(ctypes.c_void_p(address), ctypes.c_size_t(size), vector):
                    raise OSError(ctypes.get_errno(), "mincore")
            total += pages
            available += sum(value & 1 for value in vector)
    return available * 1_000_000 // total


def prepare_cache(files, cohort):
    initial = resident(files)
    buffer = bytearray(1024 * 1024)
    for file in files:
        with file.open("rb", buffering=0) as stream:
            while stream.readinto(buffer):
                pass
        if cohort == "cool":
            pages_to_evict = (file.stat().st_size // PAGE) // 4
            if pages_to_evict:
                with file.open("rb") as stream:
                    os.posix_fadvise(stream.fileno(), 0, pages_to_evict * PAGE, os.POSIX_FADV_DONTNEED)
    prepared = resident(files)
    if not (prepared >= 900000 if cohort == "warm" else 500000 <= prepared < 900000):
        raise RuntimeError(f"{cohort} precondition missed at {prepared} ppm")
    return initial, prepared


def frame(request):
    kind, *params = request
    if kind == "analytic_literal":
        return (sql(ANALYTIC.format(amount=AMOUNT + "::numeric") + str(params[0])),)
    if kind == "analytic_bind":
        params.append(AMOUNT)
    _, oids = QUERIES[kind]
    data = [struct.pack(FORMAT[oid], value) if oid in FORMAT else value.encode()
            for oid, value in zip(oids, params, strict=True)]
    inputs = struct.pack("!H", len(oids)) + b"".join(struct.pack("!H", int(oid in FORMAT)) for oid in oids)
    inputs += struct.pack("!H", len(data)) + b"".join(struct.pack("!I", len(value)) + value for value in data)
    return (message(b"B", b"\0" + kind.encode() + b"\0" + inputs + b"\0\0"),
            message(b"D", b"P\0"), message(b"E", b"\0" + struct.pack("!I", 0)), message(b"S"))


def describe(payload):
    count, = struct.unpack_from("!H", payload)
    column = struct.Struct("!IhIhih")
    offset = 2
    fields = []
    for _ in range(count):
        end = payload.index(b"\0", offset)
        name = payload[offset:end].decode()
        _, _, oid, _, typmod, fmt = column.unpack_from(payload, end + 1)
        fields.append((name, oid, typmod, fmt))
        offset = end + 1 + column.size
    if offset != len(payload):
        raise ValueError("unexpected RowDescription length")
    return fields


def perform(wire, request):
    payload = b"".join(frame(request))
    start = time.monotonic_ns()
    wire.write(payload)
    wire.flush()
    first = state = types = None
    replies = []
    while True:
        kind, length = struct.unpack("!cI", wire.read(5))
        value = wire.read(length - 4)
        if kind == b"D":
            if first is None:
                first = time.monotonic_ns()
            replies.append((kind, value))
        if kind == b"E":
            state = next((field[1:].decode() for field in value.split(b"\0") if field.startswith(b"C")), "error")
        if kind == b"T":
            types = describe(value)
        if kind == b"Z":
            end = time.monotonic_ns()
            break
    return {"start_ns": start, "end_ns": end, "first_row_ns": first - start if first is not None else None,
            "completion_ns": end - start, "sqlstate": state or "00000", "transaction": value.decode(),
            "row_count": len(data_rows(replies)), "types": types,
            "rows_sha256": hashlib.sha256(b"".join(message(kind, value) for kind, value in replies)).hexdigest()}


def backend_identity(wire, pid):
    # Take the proof after the timed reads. The stock backend must have no
    # extension preloads or extension GUCs, regardless of catalogue objects.
    statement = "SELECT " + ", ".join(f"current_setting('{name}', true)" for name in contract.BASELINE_SETTINGS)
    values, = data_rows(query(wire, statement))
    settings = {name: None if value is None else value.decode()
                for name, value in zip(contract.BASELINE_SETTINGS, values, strict=True)}
    try:
        maps = Path(f"/proc/{pid}/maps").read_text().splitlines()
    except OSError:
        modules, maps_status = None, "unavailable"
    else:
        paths = (line.split(maxsplit=5)[-1].removesuffix(" (deleted)") for line in maps)
        modules = sorted({Path(path).name for path in paths if Path(path).name in contract.EXTENSION_LIBRARIES})
        maps_status = "read"
    return {"settings": settings, "mapped_extension_libraries": modules, "maps_status": maps_status,
            "cpu_affinity": sorted(os.sched_getaffinity(pid))}


def work(socket, mode, requests, worker, workers, synchronize, stages, calibration):
    with connect(socket, timeout=120) as wire:
        work_mem_kb = calibration_work_mem(calibration)
        configuration = calibration_configuration(calibration)
        for setting in session_settings(calibration):
            query(wire, "SET " + setting)
        if mode != "postgresql":
            query(wire, "SET pg_qi.routing_mode=" + mode)
            query(wire, "SET duckdb.force_execution=off")
            if one_value(wire, "SHOW pg_qi.qualified_evidence_version") != b"1":
                raise ValueError("expected qualified execution receipt V1")
            if stages:
                query(wire, "SET pg_qi.measure_select_stages=on")
        pid = int(one_value(wire, "SELECT pg_backend_pid()"))
        observed_configuration = observe_configuration(wire, work_mem_kb, configuration)
        for name, (statement, oids) in QUERIES.items():
            parameters = struct.pack("!H", len(oids)) + b"".join(struct.pack("!I", oid) for oid in oids)
            parse = name.encode() + b"\0" + statement.encode() + b"\0" + parameters
            checked(send(wire, message(b"P", parse), message(b"S")), b"I")
        synchronize.wait()
        rows = []
        for index in range(worker, len(requests), workers):
            sample = perform(wire, requests[index])
            sample.update(index=index, worker=worker, request_sha256=contract.object_sha256(requests[index]))
            if mode != "postgresql":
                sample["receipt"] = one_value(wire, "SHOW pg_qi.qualified_evidence").decode()
                if stages:
                    sample["stages"] = one_value(wire, "SHOW pg_qi.select_stage_timings").decode()
            rows.append(sample)
        hwm_kib = next(int(line.split()[1]) for line in Path(f"/proc/{pid}/status").read_text().splitlines()
                       if line.startswith("VmHWM:"))
        writes = {
            entry.split(":")[0]: int(entry.split(":")[1])
            for entry in Path(f"/proc/{pid}/io").read_text().splitlines()
            if entry.startswith(("wchar:", "write_bytes:"))
        }
        synchronize.wait()
        # All workers have finished their timed requests before the identity query.
        actual = backend_identity(wire, pid)
        actual["postgres_configuration"] = observed_configuration
        actual["postgres_configuration_after"] = observe_configuration(wire, work_mem_kb, observed_configuration)
        plans = data_rows(query(wire, "SELECT name, generic_plans, custom_plans FROM pg_prepared_statements"))
        actual["prepared_plan_counts"] = {name.decode(): [int(generic), int(custom)] for name, generic, custom in plans}
        expected = {name: [0, sum(requests[index][0] == name for index in range(worker, len(requests), workers))]
                    for name in QUERIES}
        if actual["prepared_plan_counts"] != expected:
            raise ValueError("timed QIB backend used different prepared plan classes from the frozen workload")
        return rows, {"pid": pid, "worker": worker, "rss_hwm_kib": hwm_kib, **writes, **actual}


@contextmanager
def server(pilot, prefix, site, mode, clients, log, preload=None):
    unit = f"qib06-{uuid.uuid4().hex}.service"
    bin_dir = prefix / "bin"
    lib = command(bin_dir / "pg_config", "--pkglibdir")
    socket = pilot / "socket"
    if (pilot / "data/postmaster.pid").exists():
        raise ValueError("the pilot fixture already has a postmaster")
    if preload is None:
        preload = "" if mode == "postgresql" else f"pg_duckdb,{site},pg_qi"
    settings = ("listen_addresses=", f"max_connections={clients + 1}", "superuser_reserved_connections=0",
                f"shared_preload_libraries={preload}", "autovacuum=off", "max_wal_size=64MB", "min_wal_size=32MB",
                "log_line_prefix=%m [%p] ")
    if mode != "postgresql":
        settings += ("duckdb.enable_external_access=off", "duckdb.autoinstall_known_extensions=off",
                     "duckdb.autoload_known_extensions=off", "duckdb.threads=1",
                     f"duckdb.max_memory={contract.DUCKDB_MAX_MIB}",
                     f"duckdb.max_temp_directory_size={contract.SPILL_MAX_MIB}MB",
                     "duckdb.max_workers_per_postgres_scan=0")
    uid = os.getuid()
    if uid == 0:
        raise ValueError("run the pilot as the unprivileged owner of its PostgreSQL fixture")
    command("sudo", "-n", "systemd-run", "--quiet", "--collect", f"--unit={unit}",
            f"--uid={uid}", f"--property=MemoryMax={contract.MEMORY_MAX}", "--property=MemoryAccounting=yes",
            "--property=LimitAS=3221225472", f"--property=StandardError=append:{log}",
            f"--setenv=LD_LIBRARY_PATH={lib}:{prefix / 'lib'}", bin_dir / "postgres", "-D", pilot / "data",
            "-k", socket, *(argument for setting in settings for argument in ("-c", setting)))
    try:
        if str(site) in preload.split(",") and (site.parent / "seal-binding.json").is_file():
            seal = command("bash", site.parent / "wait-seal.sh", log, "ready")
            from ..select_site.seal_binding import read_binding
            if read_binding(site.parent)["binding_sha256"] not in seal:
                raise ValueError("the copied pilot heap did not establish the expected data seal")
        for _ in range(300):
            if subprocess.run([bin_dir / "pg_isready", "-q", "-h", socket, "-d", "postgres"]).returncode == 0:
                break
            time.sleep(.1)
        else:
            raise RuntimeError(f"{unit} did not start")
        group = command("systemctl", "show", unit, "-p", "ControlGroup", "--value")
        group = Path("/sys/fs/cgroup") / group.lstrip("/")
        if (group / "memory.max").read_text().strip() != str(contract.MEMORY_MAX):
            raise RuntimeError("approved isolated memory limit is unavailable")
        yield socket, group
    finally:
        subprocess.run(["sudo", "-n", "systemctl", "stop", unit], check=False, capture_output=True)
        if (pilot / "data/postmaster.pid").exists():
            raise RuntimeError(f"{unit} did not stop; leave the fixture in place")
        if str(site) in preload.split(",") and (site.parent / "seal-binding.json").is_file():
            subprocess.run(["bash", site.parent / "check-server-log.sh", log], check=True)


def visit(pilot, prefix, site, block, mode, log, stages):
    calibration = json.loads((site.parent / "calibration.json").read_text())
    with server(pilot, prefix, site, mode, block["clients"], log) as (socket, group):
        initial, prepared = prepare_cache(relation_paths(pilot), block["cache"])
        requests, workers = block["queries"], block["clients"]
        rows, process_stats = [], []
        synchronize = threading.Barrier(workers, timeout=300)
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
            jobs = [executor.submit(work, socket, mode, requests, worker, workers, synchronize, stages, calibration)
                    for worker in range(workers)]
            try:
                for job in concurrent.futures.as_completed(jobs):
                    samples, stats = job.result()
                    rows.extend(samples)
                    process_stats.append(stats)
            finally:
                synchronize.abort()
        for row in rows:
            row["kind"] = requests[row["index"]][0]
        return {
            "mode": mode, "cache_initial_ppm": initial, "cache_prepared_ppm": prepared,
            "cache_after_ppm": resident(relation_paths(pilot)), "memory_peak_bytes": int((group / "memory.peak").read_text()),
            "backend_observations": process_stats, "requests": sorted(rows, key=lambda row: row["index"]),
        }


def installed_identity(build, site, calibration):
    revision = (build / "compiled-revision.txt").read_text().strip()
    if not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("the installation needs an exact compiled source revision")
    subprocess.run(["sha256sum", "--check", "--strict", "--quiet", "install.sha256"], cwd=build, check=True)
    prefix = build / "prefix"
    bin_dir = prefix / "bin"
    lib = Path(command(bin_dir / "pg_config", "--pkglibdir")).resolve()
    if not lib.is_relative_to(prefix.resolve()):
        raise ValueError("pg_config points outside the verified prefix")
    paths = [bin_dir / "postgres", *(lib / name for name in ("pg_qi.so", "pg_duckdb.so", "libduckdb.so")), site, calibration]
    profile = json.loads(calibration.read_text())
    if "data_seal_sha256" in profile:
        from ..select_site.seal_binding import read_binding
        if read_binding(site.parent)["binding_sha256"] != profile["data_seal_sha256"]:
            raise ValueError("the pilot site and calibration use different data seals")
        paths.append(site.parent / "seal-binding.json")
    return {
        "revision": revision,
        "dependencies": contract.file_sha256(build / "dependency-source-manifest.txt"),
        "binaries": [dict(path=str(path), sha256=contract.file_sha256(path)) for path in paths],
        "postgres": command(bin_dir / "postgres", "--version"),
    }


def fixture_inputs(pilot):
    root = pilot / "frozen"
    checksums = {}
    for line in (root / "SHA256SUMS").read_text().splitlines():
        checksum, name = line.split()
        if name in checksums:
            raise ValueError(f"duplicate frozen input {name}")
        checksums[name] = checksum
    contract.check_seal(root, checksums, ("corpus.json", "oltp.sql"))
    return checksums


def run_purpose(smoke, stages, cells):
    if cells:
        return "diagnostic-focused" if stages else "focused"
    return "diagnostic-smoke" if stages else "smoke" if smoke else "confirmation"


def driver_identity():
    """Hash every module that issues statements in a timed session or judges the run."""
    site = Path(__file__).parents[1] / "select_site"
    shared = (Path(protocol.__file__), site / "measurement_plan.py", site / "seal_binding.py")
    return {path.name: contract.file_sha256(path) for path in (*sorted(Path(__file__).parent.glob("*.py")), *shared)}


def run_manifest(pilot, build, site, calibration, smoke, stages, cells=None, attempt_id=None):
    profile = json.loads(calibration.read_text())
    configuration = calibration_configuration(profile)
    if configuration is not None:
        if scope_work_mem(site.parent) != calibration_work_mem(profile) or site_configuration(site.parent) != configuration:
            raise ValueError("pilot site scope differs from the fitted memory/I/O profile")
    if attempt_id is not None:
        seal = profile.get("data_seal_sha256", "")
        if not isinstance(seal, str) or not re.fullmatch(r"[0-9a-f]{64}", seal):
            raise ValueError("a planned attempt requires the independently bound site seal")
    frozen = fixture_inputs(pilot)
    files = [pilot / "relations.tsv", *relation_paths(pilot)]
    return {
        "schema": contract.RUN_SCHEMA,
        "purpose": run_purpose(smoke, stages, cells),
        **({"attempt_id": attempt_id} if attempt_id is not None else {}),
        **({"cells": [list(cell) for cell in cells]} if cells else {}),
        "installation": installed_identity(build, site, calibration),
        "fixture": contract.seal(pilot, (str(path.relative_to(pilot)) for path in files)),
        "corpus": frozen["corpus.json"],
        "oltp": frozen["oltp.sql"],
        "calibration": contract.file_sha256(calibration),
        "driver": driver_identity(),
        "postgres_session_settings": list(session_settings(profile)),
        **({"postgres_configuration": configuration} if configuration is not None else {}),
        "protocol": {"simple": "analytic_literal", "extended": sorted(QUERIES),
                     "integer_parameters": "binary", "numeric_parameter": "text", "results": "text"},
        "host": {"kernel": platform.release(), "machine": platform.machine(), "python": platform.python_version(),
                 "cpu_affinity": sorted(os.sched_getaffinity(0)),
                 "cpu_model": next(line.split(":", 1)[1].strip() for line in Path("/proc/cpuinfo").read_text().splitlines()
                                   if line.startswith("model name")),
                 "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                 "mem_total_kib": int(next(line.split()[1] for line in Path("/proc/meminfo").read_text().splitlines()
                                           if line.startswith("MemTotal:")))},
        "stock_baseline": "empty preloads, absent extension GUCs in actual timed backends",
        "cache_policy": "page-cache residency from mincore, evict first quarter for cool",
        "fixture_path": str(pilot),
        "fixture_storage": storage.describe(pilot / "data/base"),
    }


def smoke_schedule():
    # These inputs are outside the frozen confirmation corpus.
    queries = [["analytic_literal", SMOKE_THRESHOLD], ["analytic_bind", SMOKE_THRESHOLD],
               ["object", -1], ["edge", -1, -1, 0], ["range", -2, -1, 0, -1, -1, 0, 10]]
    random.Random(12).shuffle(queries)
    block = dict(clients=1, cache="warm", index=-1, queries=queries)
    return [(block, mode) for mode in contract.MODES]


def check_smoke(visits, calibration):
    results = {visit["mode"]: visit["requests"] for visit in visits}
    native = results["postgresql"]
    fields = ("row_count", "types", "rows_sha256", "sqlstate", "transaction")
    for mode, rows in results.items():
        for reference, observed in zip(native, rows, strict=True):
            if any(observed[key] != reference[key] for key in fields) or observed["sqlstate"] != "00000":
                raise ValueError(f"smoke result diverged in {mode}")
    selections = {}
    for visit in visits:
        mode = visit["mode"]
        verify = (contract.stock_baseline_valid if mode == "postgresql" else
                  lambda backend: contract.loaded_mode_valid(backend, mode, calibration.get("data_seal_sha256")))
        if not all(verify(backend) for backend in visit["backend_observations"]):
            raise ValueError(f"smoke did not establish the actual {mode} baseline or loaded configuration")
    for mode, rows in results.items():
        sequences = {}
        selections[mode] = 0
        for row in rows:
            fields = report.receipt_fields(row.get("receipt", ""))
            report.check_receipt_sequence(row, fields, sequences, f"smoke/{mode}/{row['index']}")
            delegated, invalid = report.check_receipt(mode, 1, row, fields, calibration, strict=True)
            if invalid:
                raise ValueError(f"unexpected engine or missing attestation in {mode}")
            selections[mode] += delegated
    if selections["qualified"] == 0:
        raise ValueError("smoke requires a witnessed DuckDB execution")
    return selections


def stage_comparison(observations):
    results = {}
    for visit in observations:
        mode = visit["mode"]
        if mode == "postgresql":
            continue
        samples = []
        for row in visit["requests"]:
            receipt = report.receipt_fields(row["receipt"])
            stages = report.receipt_fields(row["stages"])
            if stages["version"] != "1" or stages["receipt_sequence"] != receipt.get("sequence", "0"):
                raise ValueError("stage record does not match the same execution receipt")
            values = {key: None if value == "na" else int(value)
                      for key, value in stages.items() if key.endswith("_ns")}
            if values["first_row_ns"] is not None and not 0 <= values["first_row_ns"] <= values["run_ns"]:
                raise ValueError("invalid server first-row and completion times")
            planner = values["planner_ns"] or 0
            client_first = row["first_row_ns"]
            values.update(
                clients=visit.get("clients"), cache=visit.get("cache"), index=visit.get("index"),
                kind=row["kind"],
                engine=receipt.get("engine", "postgresql"),
                client_first_row_ns=client_first,
                client_completion_ns=row["completion_ns"],
                completion_residual_ns=row["completion_ns"] - values["run_ns"] - planner,
                first_row_residual_ns=(client_first - values["first_row_ns"] - planner
                                       if client_first is not None and values["first_row_ns"] is not None else None),
            )
            samples.append(values)
        results.setdefault(mode, []).extend(samples)
    return results


def replay(pilot, build, site, output, smoke, resume, stages, cells=None, attempt_id=None, expected_identity=None):
    source = pilot / "frozen/corpus.json"
    calibration = site.parent / "calibration.json"
    manifest = run_manifest(pilot, build, site, calibration, smoke, stages, cells, attempt_id)
    identity = contract.object_sha256(manifest)
    if expected_identity is not None and identity != expected_identity:
        raise ValueError("actual run manifest differs from the prospectively frozen identity")
    observed_path = output / "visits.jsonl"
    corpus = json.loads(source.read_text())
    if cells:
        planned = contract.focused_schedule(corpus, cells)
    else:
        planned = smoke_schedule() if smoke else contract.schedule(corpus)
    visits = []
    if resume:
        if smoke or cells or (output / "seal.json").exists():
            raise ValueError("only a stopped unsealed confirmation can be resumed")
        if json.loads((output / "manifest.json").read_text()) != manifest:
            raise ValueError("the resumed run has a different input or build identity")
        contract.check_seal(output, {"corpus.json": manifest["corpus"], "calibration.json": manifest["calibration"]},
                            ("corpus.json", "calibration.json"))
        visits = contract.load_jsonl(observed_path.read_bytes())
        contract.validate_visits(corpus, visits, identity, allow_prefix=True)
    else:
        output.mkdir(mode=0o700)
        (output / "logs").mkdir(mode=0o700)
        contract.write_json(output / "manifest.json", manifest)
        shutil.copyfile(source, output / "corpus.json")
        shutil.copyfile(calibration, output / "calibration.json")
    with observed_path.open("a" if resume else "x", buffering=1) as stream:
        for i in range(len(visits), len(planned)):
            block, mode = planned[i]
            print(f"{i + 1}/{len(planned)} clients={block['clients']} cache={block['cache']} mode={mode}", flush=True)
            log = output / "logs" / f"{i:03d}-{mode}-{uuid.uuid4().hex[:8]}.log"
            evidence = visit(pilot, build / "prefix", site, block, mode, log, stages)
            evidence.update(index=block["index"], clients=block["clients"], cache=block["cache"], ordinal=i, run=identity)
            stream.write(json.dumps(evidence, allow_nan=False) + "\n")
            os.fsync(stream.fileno())
            visits.append(evidence)
    if cells:
        result = report.focused(corpus, visits, cells, identity, json.loads((output / "calibration.json").read_text()))
        if stages:
            result["phase_comparison"] = stage_comparison(visits)
        contract.write_json(output / "focused.json", result)
        if not result["valid"]:
            print(f"INVALID focused run: errors {result['errors']}, parity failures {result['parity_failures']}, "
                  f"unexpected delegations {result['unexpected_delegations']}", flush=True)
        for name, cell in result["cells"].items():
            if "p95_overhead" in cell:
                print(name, *(f"{limit}={cell[limit + '_overhead']['delta_ns'] / 1e3:+.1f}us "
                              f"{cell[limit + '_overhead']['status']}" for limit in ("p95", "p99")), flush=True)
    elif smoke:
        selections = check_smoke(visits, json.loads((output / "calibration.json").read_text()))
        result = {"status": "PASS", "run": identity, "duckdb": selections}
        if stages:
            result["phase_comparison"] = stage_comparison(visits)
        contract.write_json(output / "smoke.json", result)
        print(f"Smoke DuckDB selections: {selections}", flush=True)
    else:
        from .controls import collect
        controls = output / "controls.json"
        if not controls.exists():
            contract.write_json(controls, collect(pilot, build / "prefix", site, output / "logs"))
        contract.validate_visits(corpus, visits, identity)
    if run_manifest(pilot, build, site, calibration, smoke, stages, cells, attempt_id) != manifest:
        raise ValueError("the pilot fixture or installation changed during measurement")
    artifacts = ("manifest.json", "corpus.json", "calibration.json", "visits.jsonl",
                 "focused.json" if cells else "smoke.json" if smoke else "controls.json")
    contract.write_json(output / "seal.json", contract.seal(output, artifacts))
    print(f"Seal SHA-256 {contract.file_sha256(output / 'seal.json')}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pilot", type=Path)
    parser.add_argument("build", type=Path)
    parser.add_argument("site", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--smoke", action="store_true", help="use independent probe inputs outside confirmation")
    parser.add_argument("--resume", action="store_true", help="resume a verified stopped confirmation prefix")
    parser.add_argument("--stage-timings", action="store_true",
                        help="collect a separate diagnostic smoke or focused run with timings")
    parser.add_argument("--cells", help="replay only the confirmation visits of these cells, such as 1/cool,4/cool")
    parser.add_argument("--attempt-id", help="unique identifier for a prospectively planned attempt")
    parser.add_argument("--freeze-manifest", action="store_true", help="write the run manifest to output without measuring")
    parser.add_argument("--expected-run-identity", help="canonical SHA-256 printed by a previous manifest freeze")
    args = parser.parse_args()
    cells = None
    if args.cells:
        if args.smoke or args.resume:
            parser.error("--cells is a separate focused run")
        try:
            cells = tuple((int(clients), cache) for clients, cache in
                          (cell.split("/") for cell in args.cells.split(",")))
        except ValueError:
            parser.error("--cells takes clients/cache pairs, such as 1/cool,4/cool")
    if args.stage_timings and not (args.smoke or cells):
        parser.error("--stage-timings belongs to a separate --smoke or --cells run")
    if args.attempt_id is not None and not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", args.attempt_id):
        parser.error("--attempt-id must identify a single planned attempt")
    if (args.freeze_manifest and args.expected_run_identity) or (args.resume and args.attempt_id):
        parser.error("freeze and execution are separate, and a bound attempt cannot be resumed")
    if bool(args.attempt_id) != bool(args.freeze_manifest or args.expected_run_identity):
        parser.error("a planned attempt needs --attempt-id with --freeze-manifest or --expected-run-identity")
    pilot = args.pilot.resolve()
    with (pilot / "run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.freeze_manifest:
            site = args.site.resolve()
            manifest = run_manifest(pilot, args.build.resolve(), site, site.parent / "calibration.json",
                                    args.smoke, args.stage_timings, cells, args.attempt_id)
            contract.write_json(args.output.resolve(), manifest)
            print(f"Frozen run identity {contract.object_sha256(manifest)}", flush=True)
            return
        replay(pilot, args.build.resolve(), args.site.resolve(), args.output.resolve(), args.smoke,
               args.resume, args.stage_timings, cells, args.attempt_id, args.expected_run_identity)


if __name__ == "__main__":
    main()
