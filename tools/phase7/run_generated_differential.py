#!/usr/bin/env python3
"""Acquire and replay the seeded corpus in a verified disposable cluster."""

from __future__ import annotations

import argparse
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.phase5.corpus_oracle import load_json, write_json_exclusive
from tools.phase7.generated_differential import (FIXED_SEEDS, MAX_SEED, WORKER_MODES,
    Case, FixtureSize, ParallelFinishWatch, case_verdict, failure_signature, fixture_sql,
    generate_cases, reduce_fixture, reduction_fields)
from tools.phase7.run_differential import private_directory
from tools.phase7.witness_record import parse_witness


SITE_SQL = ("SELECT system_identifier::text || ':' || "
            "pg_catalog.current_setting('pg_qi.site_build_id', true) || ':' || "
            "pg_catalog.current_setting('server_version_num') || ':' || "
            "(EXTRACT(EPOCH FROM pg_catalog.pg_postmaster_start_time()) * 1000000)::bigint::text "
            "FROM pg_catalog.pg_control_system()")
WAIT_FILTER = ("backend_type = 'client backend' AND application_name = :'app' "
               "AND state = 'active' AND wait_event_type = 'IPC' "
               "AND wait_event = 'ParallelFinish'")


class CorpusError(RuntimeError):
    pass


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_text(path: Path, text: str) -> str:
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        output.write(text)
    return sha256(path)


def assignments(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text().splitlines() if "=" in line)


def provider_runtime_identity(provider: Path, duckdb: Path, pid: int) -> dict:
    linkage = subprocess.run(["ldd", str(provider)], check=True, capture_output=True,
                             text=True, timeout=10).stdout
    resolved = re.findall(r"(?m)^\s*libduckdb\.so\s+=>\s+(\S+)\s+\(", linkage)
    if len(resolved) != 1 or Path(resolved[0]).resolve() != duckdb.resolve():
        raise CorpusError("provider resolves a different DuckDB library")
    mapped = set()
    for line in Path(f"/proc/{pid}/maps").read_text().splitlines():
        parts = line.split(maxsplit=5)
        if len(parts) == 6 and parts[5].startswith("/") and not parts[5].endswith(" (deleted)"):
            mapped.add((Path(parts[5]).resolve(), int(parts[4])))
    for library in (provider, duckdb):
        if (library.resolve(), library.stat().st_ino) not in mapped:
            raise CorpusError("private postmaster did not load the attested provider library")
    return {"pg_duckdb": str(provider.resolve()), "libduckdb": str(duckdb.resolve()),
            "libduckdb_sha256": sha256(duckdb)}


def build_identity(args) -> dict:
    provider = assignments(args.provider_manifest)
    pins = assignments(ROOT / "deps/pg_duckdb.env")
    for field, pin in (("pg_duckdb_source", "PG_DUCKDB_SHA"),
                       ("pg_duckdb_patch_tree", "PG_DUCKDB_QUALIFIED_TREE"),
                       ("duckdb_source", "DUCKDB_SHA")):
        if provider.get(field) != pins[pin]:
            raise CorpusError(f"provider manifest does not match {pin}")
    expected_prefix = args.provider_manifest.parent / "prefix"
    if args.pg_config.resolve() != (expected_prefix / "bin/pg_config").resolve():
        raise CorpusError("PG_CONFIG does not identify the provider manifest installation")
    install = {}
    for line in (args.provider_manifest.parent / "install.sha256").read_text().splitlines():
        digest, name = line.split(maxsplit=1)
        install[name] = digest
    for name in ("prefix/bin/postgres", "prefix/lib/postgresql/pg_duckdb.so",
                 "prefix/lib/postgresql/libduckdb.so"):
        if sha256(args.provider_manifest.parent / name) != install.get(name):
            raise CorpusError(f"installed binary identity differs: {name}")
    runtime = provider_runtime_identity(expected_prefix / "lib/postgresql/pg_duckdb.so",
                                        expected_prefix / "lib/postgresql/libduckdb.so",
                                        args.postmaster_pid)
    if runtime["libduckdb_sha256"] != install["prefix/lib/postgresql/libduckdb.so"]:
        raise CorpusError("loaded DuckDB library digest differs")
    if not re.fullmatch(r"[a-f0-9]{40}", args.source_revision):
        raise CorpusError("source revision must be the full tested Git SHA")
    if args.source_revision.encode() not in args.pg_qi_library.read_bytes():
        raise CorpusError("compiled pg_qi library lacks the tested source identity")
    if provider["postgres_build_identity"].encode() not in args.pg_qi_library.read_bytes():
        raise CorpusError("compiled pg_qi library lacks the server build identity")
    binaries = {"postgres": install["prefix/bin/postgres"],
                "pg_duckdb": install["prefix/lib/postgresql/pg_duckdb.so"],
                "libduckdb": install["prefix/lib/postgresql/libduckdb.so"],
                "pg_qi": sha256(args.pg_qi_library),
                "execution_witness": sha256(args.witness_library),
                "differential_driver": sha256(args.driver)}
    return {"source_revision": args.source_revision, "provider_manifest": provider,
            "provider_manifest_sha256": sha256(args.provider_manifest),
            "binaries_sha256": binaries, "provider_runtime": runtime,
            "python_version": sys.version.split()[0]}


def conninfo_value(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


class Lab:
    def __init__(self, args):
        self.args = args
        self.pgbin = args.pg_config.parent
        self.counter = 0
        self.environment = dict(os.environ)
        for key in ("PGHOST", "PGHOSTADDR", "PGPORT", "PGDATABASE", "PGUSER",
                    "PGOPTIONS", "PGSERVICE", "PGSERVICEFILE", "PGAPPNAME"):
            self.environment.pop(key, None)

    def psql(self, database: str, sql: str, variables=(), timeout: int = 60) -> str:
        command = [str(self.pgbin / "psql"), "-XAtw", "-F", "\t", "-v", "ON_ERROR_STOP=1",
                   "-h", str(self.args.socket), "-p", str(self.args.port),
                   "-U", self.args.user, "-d", database]
        for key, value in variables:
            command.extend(("-v", f"{key}={value}"))
        result = subprocess.run(command, input=sql, text=True, capture_output=True,
                                timeout=timeout, env=self.environment)
        if result.returncode:
            raise CorpusError(f"private psql failed: {result.stderr[:4096]}")
        return result.stdout

    def attest(self) -> None:
        actual = self.psql("postgres", SITE_SQL + ";").strip()
        if actual != self.args.site_binding:
            raise CorpusError("disposable PostgreSQL site identity differs")
        preloads = self.psql("postgres", "SHOW shared_preload_libraries;").strip()
        for library in (self.args.pg_qi_library, self.args.witness_library,
                        self.args.provider_manifest.parent / "prefix/lib/postgresql/pg_duckdb.so"):
            if str(library).removesuffix(".so") not in preloads:
                raise CorpusError("disposable cluster preload identity differs")

    def setup(self, seed: int, size: FixtureSize, directory: Path) -> tuple[str, str]:
        self.attest()
        self.counter += 1
        database = f"pq94_{seed:x}_{self.counter}"
        directory.mkdir(mode=0o700, parents=True)
        sql = fixture_sql(seed, size)
        fixture_digest = write_text(directory / "fixture.sql", sql)
        self.psql("postgres", f"CREATE DATABASE {database};")
        setup = self.psql(database, sql, timeout=120)
        write_text(directory / "fixture.log", setup)
        return database, fixture_digest

    def sample(self, app: str) -> set[tuple[int, str, str]]:
        rows = self.psql("postgres",
            f"SELECT pid, backend_start, query_start FROM pg_stat_activity WHERE {WAIT_FILTER};",
            (("app", app),), timeout=5)
        return {(int(pid), start, query) for pid, start, query in
                (line.split("\t") for line in rows.splitlines())}

    def cancel(self, app: str, key: tuple[int, str, str]) -> str:
        pid, start, query = key
        return self.psql("postgres",
            f"SELECT pg_cancel_backend(pid) FROM pg_stat_activity WHERE {WAIT_FILTER} "
            "AND pid = :'pid'::integer AND backend_start = :'started'::timestamptz "
            "AND query_start = :'query'::timestamptz;",
            (("app", app), ("pid", pid), ("started", start), ("query", query)), timeout=5)

    def conninfo(self, database: str, app: str, workers: int) -> str:
        settings = {"host": str(self.args.socket), "port": str(self.args.port),
                    "dbname": database, "user": self.args.user, "application_name": app,
                    "options": f"-c duckdb.max_workers_per_postgres_scan={workers} -c TimeZone=UTC"}
        return " ".join(f"{key}={conninfo_value(value)}" for key, value in settings.items())


def stop_owned_process(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=10)


def run_owned_case(lab: Lab, command: list[str], app: str, directory: Path) -> tuple[int, str | None]:
    watchdog = ParallelFinishWatch()
    fault = None
    start = time.monotonic()
    deadline = start + lab.args.case_timeout
    next_sample = start
    with ((directory / "runner.stdout").open("xb") as out,
          (directory / "runner.stderr").open("xb") as err,
          (directory / "watchdog.jsonl").open("x", encoding="utf-8") as log):
        process = subprocess.Popen(command, stdout=out, stderr=err, start_new_session=True,
                                   env=lab.environment)
        try:
            while process.poll() is None:
                now = time.monotonic()
                if now >= deadline:
                    fault = "case_watchdog_timeout"
                    break
                if now >= next_sample:
                    try:
                        keys = lab.sample(app)
                        if keys:
                            log.write(json.dumps({"elapsed_seconds": now - start,
                                                  "parallel_finish": sorted(keys)}) + "\n")
                            log.flush()
                        stuck = watchdog.observe(keys, time.monotonic())
                        if stuck:
                            for key in stuck:
                                response = lab.cancel(app, key).strip()
                                log.write(json.dumps({"wait": "ParallelFinish",
                                                      "identity": key, "cancel": response}) + "\n")
                                log.flush()
                                if response == "":
                                    watchdog.forget(key)
                                elif response in ("t", "f"):
                                    fault = "parallel_finish_watchdog"
                                else:
                                    raise CorpusError("invalid watchdog cancellation result")
                            if fault:
                                break
                    except (CorpusError, OSError, subprocess.TimeoutExpired, ValueError) as exc:
                        fault = "watchdog_observation_failed"
                        log.write(json.dumps({"error": str(exc)}) + "\n")
                        break
                    next_sample = time.monotonic() + 1
                time.sleep(0.1)
        finally:
            stop_owned_process(process)
        log.write(json.dumps({"elapsed_seconds": time.monotonic() - start,
                              "fault": fault, "exit": process.returncode}) + "\n")
    return process.returncode, fault


def failure_context(oracle: dict, directory: Path) -> dict:
    """Retain the failing comparison and stable arm evidence across replays."""
    arms = {}
    for arm in ("native", "forced", "shadow"):
        path = directory / f"{arm}.receipt.json"
        if not path.exists():
            arms[arm] = None
            continue
        try:
            receipt = load_json(path)
            witness = parse_witness(receipt["witness_after"])
            spool = receipt["spool"]
            arms[arm] = {"engine": witness.engine,
                         "descriptor": [asdict(column) for column in witness.columns],
                         "terminal_status": spool["terminal_status"], "sqlstate": spool["sqlstate"]}
        except (ValueError, KeyError, OSError):
            arms[arm] = {"invalid_receipt": True}
    execution = {arm: {"transaction_state": item.get("transaction_state"),
                       "provider_workers": item.get("provider_workers")}
                 for arm, item in oracle.get("execution_evidence", {}).items()}
    return {"oracle_result": oracle.get("result"), "oracle_reason": oracle.get("reason"),
            "sqlstate": oracle.get("sqlstate"),
            "comparisons": [{"arms": item.get("arms"), "reason": item.get("reason")}
                            for item in oracle.get("comparisons", []) if item.get("result") != "PASS"],
            "arms": arms, "execution": execution}


def run_case(lab: Lab, seed: int, case: Case, database: str, workers: int,
             directory: Path, fixture_digest: str) -> dict:
    directory.mkdir(mode=0o700)
    sql_sha = write_text(directory / "subject.sql", case.sql + "\n")
    manifest = {"schema_version": 3, "document_type": "pq31_differential_run",
                "run_id": f"pq94-{seed:x}-{workers}-{lab.counter}",
                "subject_id": case.name, "sql_sha256": sql_sha, "ordered": case.ordered,
                "authorization_reference": "PQ-94", "arms": ["native", "forced", "shadow"]}
    binding_args = []
    if case.bindings:
        bindings = [{"oid": oid, "value": value} for oid, value in case.bindings]
        write_text(directory / "bindings.json",
                   json.dumps(bindings, sort_keys=True, separators=(",", ":")) + "\n")
        manifest["bindings_sha256"] = sha256(directory / "bindings.json")
        binding_args = ["--bindings-file", str(directory / "bindings.json")]
    write_json_exclusive(directory / "manifest.json", manifest)
    app = f"pq94_{seed:x}_{lab.counter}_{workers}_{case.name}"
    command = [sys.executable, str(ROOT / "tools/phase7/run_differential.py"),
               "--driver", str(lab.args.driver), "--conninfo", lab.conninfo(database, app, workers),
               "--manifest", str(directory / "manifest.json"), "--sql-file", str(directory / "subject.sql"),
               "--run-root", str(directory), "--site-binding", lab.args.site_binding,
               "--provider-workers", str(workers), "--deadline-ms", str(lab.args.deadline_ms),
               *binding_args]
    code, fault = run_owned_case(lab, command, app, directory)
    result_path = directory / "result.json"
    oracle = load_json(result_path) if result_path.exists() else {
        "result": "INCONCLUSIVE", "reason": "missing_oracle_result"}
    verdict = case_verdict(oracle, workers, require_scan=case.family == "parallel_scan")
    if fault:
        verdict = {"result": "FAIL", "reason": fault}
    elif verdict["result"] == "PASS" and code != 0:
        verdict = {"result": "FAIL", "reason": "driver_exit_mismatch"}
    result = {**verdict, "seed": seed, "case": case.name, "family": case.family,
              "workers": workers, "fixture_sha256": fixture_digest, "driver_exit": code,
              "oracle_result": oracle["result"], "evidence_directory": str(directory),
              "execution_evidence": oracle.get("execution_evidence", {})}
    if result["result"] != "PASS":
        result["failure_context"] = failure_context(oracle, directory)
    write_json_exclusive(directory / "case-result.json", result)
    return result


def retain_regression(lab: Lab, seed: int, case: Case, size: FixtureSize,
                      workers: int, original: dict, directory: Path) -> dict:
    directory.mkdir(mode=0o700)
    counter = 0
    original_record = {"seed": seed, "case": asdict(case), "workers": workers,
                       "original": original, "original_size": asdict(size)}
    write_json_exclusive(directory / "regression-request.json",
                         {**original_record, "replay_pending": True})
    deadline = time.monotonic() + 300

    def replay(candidate: FixtureSize) -> dict:
        nonlocal counter
        if time.monotonic() >= deadline:
            return {"result": "INCONCLUSIVE", "reason": "reduction_budget_exhausted"}
        counter += 1
        attempt = directory / f"attempt-{counter}"
        try:
            database, digest = lab.setup(seed, candidate, attempt)
            return run_case(lab, seed, case, database, workers, attempt / "case", digest)
        except (CorpusError, OSError, ValueError, subprocess.SubprocessError) as exc:
            return {"result": "INCONCLUSIVE", "reason": "replay_acquisition_failed",
                    "error": str(exc), "evidence_directory": str(attempt)}

    failure = failure_signature(original)
    reproduced = replay(size)
    confirmed = failure_signature(reproduced) == failure
    reduced, attempts = size, []
    if confirmed and failure[0] == "FAIL":
        reduced, attempts = reduce_fixture(size, failure, replay, fields=reduction_fields(case))
    regression = {**original_record, "replay": reproduced, "confirmed": confirmed,
                  "retained_size": asdict(reduced),
                  "reduction_attempts": attempts}
    write_json_exclusive(directory / "regression.json", regression)
    return regression


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    for name in ("pg-config", "socket", "driver", "run-root", "pg-qi-library",
                 "witness-library", "provider-manifest"):
        result.add_argument(f"--{name}", type=Path, required=True)
    result.add_argument("--port", type=int, required=True)
    result.add_argument("--postmaster-pid", type=int, required=True)
    result.add_argument("--user", required=True)
    result.add_argument("--site-binding", required=True)
    result.add_argument("--source-revision", required=True)
    result.add_argument("--seed", action="append", type=int)
    result.add_argument("--random-seed", action="store_true")
    result.add_argument("--workers", action="append", type=int, choices=WORKER_MODES)
    result.add_argument("--case")
    result.add_argument("--deadline-ms", type=int, default=30000)
    result.add_argument("--case-timeout", type=int, default=150)
    for field, value in asdict(FixtureSize()).items():
        result.add_argument(f"--{field}-rows", type=int, default=value)
    return result


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    root = args.run_root
    results = []
    planned = 0
    failure = None
    regressions = []
    created = False
    try:
        if not root.is_absolute() or not 1 <= args.port <= 65535:
            raise CorpusError("an absolute private run directory and valid port are required")
        if not 1000 <= args.deadline_ms <= 60000 or not 10 <= args.case_timeout <= 300:
            raise CorpusError("invalid bounded acquisition deadline")
        root.mkdir(mode=0o700)
        private_directory(root)
        created = True
        seeds = list(args.seed or FIXED_SEEDS)
        if args.random_seed:
            seed = secrets.randbits(64)
            while seed in seeds:
                seed = secrets.randbits(64)
            seeds.append(seed)
        if len(set(seeds)) != len(seeds) or not all(0 <= seed <= MAX_SEED for seed in seeds):
            raise CorpusError("seeds must be distinct unsigned 64-bit integers")
        workers = tuple(args.workers or WORKER_MODES)
        if len(set(workers)) != len(workers):
            raise CorpusError("worker settings must be distinct")
        size = FixtureSize(**{name: getattr(args, f"{name}_rows") for name in asdict(FixtureSize())})
        if args.case and len(seeds) != 1:
            raise CorpusError("a single case replay requires one explicit seed")
        corpus = {}
        for seed in seeds:
            cases = generate_cases(seed)
            if args.case:
                cases = tuple(case for case in cases if case.name == args.case)
                if len(cases) != 1:
                    raise CorpusError("unknown generated case name")
            corpus[seed] = cases
        planned = sum(len(cases) for cases in corpus.values()) * len(workers)
        identity = build_identity(args)
        write_json_exclusive(root / "suite-manifest.json", {
            "schema_version": 1, "build": identity, "seeds": seeds,
            "workers": workers, "fixture_size": asdict(size),
            "cases": {str(seed): [asdict(case) for case in cases]
                      for seed, cases in corpus.items()},
            "fixture_sha256": {str(seed): hashlib.sha256(fixture_sql(seed, size).encode()).hexdigest()
                               for seed in seeds}, "planned": planned})
        print(f"PQ-94 seeds={seeds} workers={workers} planned={planned}", flush=True)
        lab = Lab(args)
        for seed, cases in corpus.items():
            seed_root = root / f"seed-{seed:x}"
            database, fixture_digest = lab.setup(seed, size, seed_root)
            for worker_count in workers:
                mode_root = seed_root / f"workers-{worker_count}"
                mode_root.mkdir(mode=0o700)
                for case in cases:
                    result = run_case(lab, seed, case, database, worker_count,
                                      mode_root / case.name, fixture_digest)
                    results.append(result)
                    if result["result"] != "PASS":
                        failure = result
                        print(f"PQ-94 {seed} {worker_count} {case.name}: {result['result']} {result['reason']}",
                              flush=True)
                        regressions.append(retain_regression(
                            lab, seed, case, size, worker_count, result, root / "regression"))
                        break
                if failure:
                    break
                print(f"PQ-94 seed={seed} workers={worker_count}: {len(cases)} PASS", flush=True)
            if failure:
                break
    except (CorpusError, OSError, ValueError, subprocess.SubprocessError) as exc:
        failure = failure or {"result": "INCONCLUSIVE", "reason": str(exc)}
        print(f"PQ-94 corpus acquisition failed: {exc}", file=sys.stderr)
    summary = {"result": "PASS" if not failure and len(results) == planned and planned > 0 else "FAIL",
               "planned": planned, "completed": len(results),
               "passed": sum(result["result"] == "PASS" for result in results),
               "failure": failure, "cases": results, "regressions": regressions}
    if created:
        write_json_exclusive(root / "suite-result.json", summary)
    print(f"PQ-94 {summary['result']}: {summary['passed']}/{planned} passing cases", flush=True)
    return 0 if summary["result"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
