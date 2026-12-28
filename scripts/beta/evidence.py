#!/usr/bin/env python3
"""Collect and check evidence for an exact beta source archive."""

import argparse
import gzip
import hashlib
import json
import re
import shutil
import sys
import tarfile
from pathlib import Path


SCHEMA_VERSION = 1
MODES = ("none", "address", "undefined")
ORIGINS = ("pull_request", "push", "workflow_dispatch", "azure")
STATES = ("PASS", "FAIL", "NOT_RUN")
PINS = ("postgres_source", "pg_duckdb_source", "pg_duckdb_patch_tree", "duckdb_source")
COMPONENTS = ("postgres", "pg_qi", "pg_duckdb", "auto_explain", "duckdb")
REPORT_OPTIONS = ("abort_on_error", "detect_leaks", "detect_stack_use_after_return", "halt_on_error", "print_stacktrace")
MEASUREMENT_FILES = (
    "calibration.json", "windows.h", "fit-protocol.txt",
    "training-binaries.sha256", "validation-binaries.sha256", "confirmation-binaries.sha256",
    "training-samples.json", "validation-samples.json", "confirmation-samples.json",
    "confirmation-report.json", "gates-report.json", "replacement-report.json",
    "point-reads-report.json", "point-read-samples.csv.gz",
)


def digest(source):
    checksum = hashlib.sha256()
    for data in iter(lambda: source.read(1024 * 1024), b""):
        checksum.update(data)
    return checksum.hexdigest()


def sha256(path):
    with path.open("rb") as source:
        return digest(source)


def archive_identity(path, revision):
    if not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("expected a full source SHA")
    with tarfile.open(path, "r|gz") as source:
        if source.pax_headers.get("comment") != revision:
            raise ValueError("archive does not identify the expected git commit")
    with gzip.open(path, "rb") as source:
        tar_sha256 = digest(source)
    return {"gzip_sha256": sha256(path), "tar_sha256": tar_sha256}


def settings(path):
    return dict(line.split("=", 1) for line in path.read_text().splitlines())


def status(path, exit_code=False):
    if not path.is_file():
        return "NOT_RUN"
    value = path.read_text().strip()
    if exit_code:
        return "PASS" if int(value) == 0 else "FAIL"
    if value not in STATES:
        raise ValueError(f"unknown status in {path.name}")
    return value


def gate_states(build, qualification):
    states = {
        "build": status(build / "build.exit", exit_code=True),
        "qualification": status(qualification / "qualification.exit", exit_code=True),
        **{stage: status(qualification / f"{stage}.status")
           for stage in ("functional", "measurement", "sanitizer")},
    }
    # Older retained qualification records predate the statistics-confidence suite.
    if (qualification / "stats-confidence.status").is_file():
        states["stats-confidence"] = status(qualification / "stats-confidence.status")
    return states


def is_workflow_run(url):
    return isinstance(url, str) and re.fullmatch(r"https://[^/@ ]+/[^/ ]+/[^/ ]+/actions/runs/[0-9]+", url)


def collect(args):
    build, qualification, output = args.build, args.qualification, args.output
    if args.origin != "azure" and not is_workflow_run(args.run_url):
        raise ValueError("a hosted evidence record needs its workflow run URL")
    states = gate_states(build, qualification)
    archive = archive_identity(args.archive, args.revision) if args.archive.is_file() else None
    pins = {}
    coverage = {}
    sanitizer_options = {}
    if states["build"] == "PASS":
        manifest = settings(build / "manifest.txt")
        if (manifest["pg_qi_revision"], manifest["sanitizer"]) != (args.revision, args.sanitizer):
            raise ValueError("build manifest differs from the requested revision or sanitizer")
        pins = {key: manifest[key] for key in PINS}
        if not all(re.fullmatch(r"[a-f0-9]{40}", pin) for pin in pins.values()):
            raise ValueError("invalid pinned build identity")
    if states["qualification"] == "PASS":
        if (qualification / "manifest.txt").read_bytes() != (build / "manifest.txt").read_bytes():
            raise ValueError("qualification and build manifests differ")
        if (qualification / "result.txt").read_text().strip() != f"Qualified beta PASS {args.revision}":
            raise ValueError("qualification result does not identify the expected revision")
    if states["sanitizer"] == "PASS":
        coverage = settings(qualification / "sanitizer-coverage.txt")
        expected = dict.fromkeys(COMPONENTS, args.sanitizer)
        if "pg_stat_statements.so_elf_build_id" in manifest:
            expected["pg_stat_statements"] = args.sanitizer
        if args.sanitizer == "undefined":
            expected["duckdb"] = "prebuilt"
        if args.sanitizer == "none" or coverage != expected:
            raise ValueError("sanitizer coverage does not match the instrumented build")
        runtime = settings(qualification / "sanitizer-options.txt")
        options = runtime["ASAN_OPTIONS" if args.sanitizer == "address" else "UBSAN_OPTIONS"]
        for option in options.split(":"):
            key, _, value = option.partition("=")
            if key in REPORT_OPTIONS and value in ("0", "1"):
                sanitizer_options[key] = value

    output.mkdir()
    checksums = {}

    def retain(directory, category, names):
        for name in names:
            source = directory / name
            if source.is_file():
                target = output / category / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
                checksums[f"{category}/{name}"] = sha256(target)

    retain(build, "build", ("manifest.txt", "build.exit", "sources.sha256", "install.sha256",
                           "sanitizer-coverage.txt"))
    retain(qualification, "qualification", ("manifest.txt", "qualification.exit", "functional.status",
                                           "measurement.status", "sanitizer.status", "result.txt",
                                           "sanitizer-coverage.txt", "stats-confidence.status",
                                           "stats-reference.log", "stats-fixture.log"))
    for suite in ("stats-reference", "stats-fixture"):
        retain(qualification / suite, suite, ("observations.json", "binaries.sha256", "build_ids.h",
                                             "fixture-binding.h", "fixture-seal.log", "test.log",
                                             "build.log", "setup.log"))
    for suite in ("carrier", "provider", "qualified"):
        retain(qualification / suite, suite, ("suite.status", "exit.txt"))
    pgss = qualification / "pgss"
    if pgss.is_dir():
        paths = {path for pattern in ("**/*.json", "**/binaries.sha256",
                                      "**/build_ids.h", "*-postmaster.log")
                 for path in pgss.glob(pattern)}
        retain(pgss, "pgss", ("result.txt", "fixture-binding.h", "fixture-seal.log",
                               *(str(path.relative_to(pgss)) for path in sorted(paths))))
    measured_path = qualification / "measurement-directory.txt"
    if measured_path.is_file():
        measured = Path(measured_path.read_text().strip()).resolve()
        if not measured.is_relative_to((qualification / "measure").resolve()):
            raise ValueError("measured site is outside the qualification directory")
        retain(measured, "measurement", MEASUREMENT_FILES)

    result = {
        "schema_version": SCHEMA_VERSION,
        "pg_qi_revision": args.revision,
        "archive": archive,
        "origin": args.origin,
        "run_url": args.run_url,
        "sanitizer": args.sanitizer,
        "status": states,
        "pins": pins,
        "instrumentation": coverage,
        "sanitizer_options": sanitizer_options,
        "coverage_limits": ({"duckdb": {"status": "NOT_RUN", "reason": "pinned prebuilt DuckDB"}}
                            if coverage.get("duckdb") == "prebuilt" else {}),
        "files": checksums,
    }
    (output / "evidence.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    return result


def check_release(args):
    archive = archive_identity(args.archive, args.revision)
    lanes = {}
    for index in args.evidence:
        record = json.loads(index.read_text())
        mode = record["sanitizer"]
        if mode not in MODES or mode in lanes:
            raise ValueError(f"unexpected or duplicate sanitizer lane {mode!r}")
        if record["schema_version"] != SCHEMA_VERSION or record["pg_qi_revision"] != args.revision:
            raise ValueError(f"wrong schema or revision in {index.name}")
        if record["archive"] != archive:
            raise ValueError(f"{mode} qualified a different source archive")
        for stage in ("build", "qualification", "functional"):
            if record["status"][stage] != "PASS":
                raise ValueError(f"{mode} {stage} is {record['status'][stage]}")
        if not all(re.fullmatch(r"[a-f0-9]{40}", record["pins"][key]) for key in PINS):
            raise ValueError(f"{mode} is missing pinned identities")
        required = {"build/manifest.txt", "build/install.sha256", "build/sources.sha256", "build/build.exit"}
        required.update(f"qualification/{name}" for name in (
            "manifest.txt", "result.txt", "qualification.exit", "functional.status",
            "measurement.status", "sanitizer.status",
        ))
        if mode == "none":
            if (record["origin"] not in ("push", "workflow_dispatch")
                    or not is_workflow_run(record["run_url"]) or record["status"]["measurement"] != "PASS"):
                raise ValueError("the uninstrumented measurement needs PASS from main or workflow dispatch")
            required.update(f"measurement/{name}" for name in MEASUREMENT_FILES)
        else:
            if record["status"]["sanitizer"] != "PASS":
                raise ValueError(f"{mode} sanitizer qualification is {record['status']['sanitizer']}")
            required.add("qualification/sanitizer-coverage.txt")
        if not required.issubset(record["files"]):
            raise ValueError(f"{mode} is missing evidence files: {', '.join(sorted(required - record['files'].keys()))}")
        for relative, expected in record["files"].items():
            source = (index.parent / relative).resolve()
            if not source.is_relative_to(index.parent.resolve()) or sha256(source) != expected:
                raise ValueError(f"{mode} checksum mismatch for {relative}")
        build, qualification = index.parent / "build", index.parent / "qualification"
        manifest = settings(build / "manifest.txt")
        if "pg_stat_statements.so_elf_build_id" in manifest:
            pgss_required = {"pgss/binaries.sha256", "pgss/result.txt"}
            if mode != "none" and record["instrumentation"].get("pg_stat_statements") != mode:
                raise ValueError(f"{mode} has no PGSS sanitizer coverage")
            if mode == "address":
                pgss_required.update(("pgss/asan.json", "pgss/asan-postmaster.log"))
            else:
                for track in ("top", "all"):
                    for planning in ("off", "on"):
                        profile = f"{track}-{planning}"
                        pgss_required.update(f"pgss/{profile}/{name}" for name in
                                             ("attribution.json", "controls.json", "build_ids.h", "binaries.sha256"))
                        pgss_required.add(f"pgss/{profile}-postmaster.log")
                pgss_required.update(f"pgss/{scenario}.json" for scenario in
                                     ("before-provider", "before-router", "after-provider",
                                      "unknown-inner", "unknown-outer", "wrong-build"))
            if not pgss_required.issubset(record["files"]):
                raise ValueError(f"{mode} is missing the PGSS fixture evidence")
            result = (index.parent / "pgss/result.txt").read_text().strip()
            expected = "PGSS native accounting PASS" if mode == "address" else "PGSS fixture PASS"
            if not result.startswith(expected + " "):
                raise ValueError(f"{mode} has no passing PGSS fixture result")
        if (record["status"] != gate_states(build, qualification)
                or record["pins"] != {key: manifest[key] for key in PINS}
                or (manifest["pg_qi_revision"], manifest["sanitizer"]) != (args.revision, mode)
                or (qualification / "manifest.txt").read_bytes() != (build / "manifest.txt").read_bytes()
                or (qualification / "result.txt").read_text().strip() != f"Qualified beta PASS {args.revision}"):
            raise ValueError(f"{mode} index and retained evidence differ")
        if mode != "none" and record["instrumentation"] != settings(qualification / "sanitizer-coverage.txt"):
            raise ValueError(f"{mode} index and sanitizer coverage differ")
        lanes[mode] = record
    if set(lanes) != set(MODES):
        raise ValueError("expected uninstrumented, patched ASan and patched UBSan evidence")
    if any(record["pins"] != lanes["none"]["pins"] for record in lanes.values()):
        raise ValueError("qualified lanes used different component pins")
    return {"schema_version": SCHEMA_VERSION, "pg_qi_revision": args.revision, "archive": archive,
            "technical_status": "PASS", "lanes": {mode: record["status"] for mode, record in lanes.items()}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    collect_args = commands.add_parser("collect")
    collect_args.add_argument("--origin", choices=ORIGINS, required=True)
    collect_args.add_argument("--run-url")
    collect_args.add_argument("--sanitizer", choices=MODES, required=True)
    collect_args.add_argument("--build", type=Path, required=True)
    collect_args.add_argument("--qualification", type=Path, required=True)
    collect_args.add_argument("output", type=Path)
    check_args = commands.add_parser("check-release")
    check_args.add_argument("evidence", type=Path, nargs=3)
    for command in (collect_args, check_args):
        command.add_argument("--archive", type=Path, required=True)
        command.add_argument("--revision", required=True)
    args = parser.parse_args()
    try:
        result = collect(args) if args.command == "collect" else check_release(args)
    except (OSError, EOFError, ValueError, tarfile.TarError, KeyError) as error:
        print(json.dumps({"schema_version": SCHEMA_VERSION, "pg_qi_revision": args.revision,
                          "technical_status": "FAIL", "reason": str(error)}))
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
