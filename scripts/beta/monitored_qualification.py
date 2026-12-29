#!/usr/bin/env python3
"""Freeze, execute and independently verify the PQ-102 monitored qualification."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile

SOURCE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SOURCE))
from scripts.beta.evidence import archive_identity, digest, settings, sha256
from scripts.beta.monitored_evidence import (OUTCOMES, PHASES, PROFILES, binary_hashes, frozen_pairs,
                                             inspect_attempt, read_json, require)


SCHEMA = "pg_qi.monitored_qualification.v1"
RESERVE_BYTES = 15 * 1024**3
SITE_SOURCE = SOURCE / "tools/phase7/select_site"
INPUT_FILES = ("source.tar.gz", "archive-files.sha256", "manifest.txt", "install.sha256", "sources.sha256", "build.exit",
               "fit-protocol.txt", "point-reads.json")
REQUIRED_BINARIES = {"postgres", "pg_qi.so", "pg_duckdb.so", "libduckdb.so", "auto_explain.so",
                     "pg_stat_statements.so"}
RETRY_POLICY = "No retry or continuation within the frozen plan after a terminal profile attempt."
EXCLUDED_CLAIMS = ("unmonitored", "QIB-06", "TAOBench", "other build or workload contexts")
FUNCTIONAL_PREREQUISITE = "ordinary uninstrumented qualification with BETA_MEASURE=0"
FUNCTIONAL_STATES = {"functional": "PASS", "stats-confidence": "PASS", "measurement": "NOT_RUN",
                     "sanitizer": "NOT_RUN"}
CONTROL_SETTINGS = {"PGQI_LIFECYCLE_ITERATIONS": "30", "PGQI_GATE_PAIRS": "8"}


def now():
    return datetime.now(timezone.utc).isoformat()


def write_new(path, value):
    with path.open("x") as stream:
        json.dump(value, stream, indent=2, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def sha_manifest(path):
    files = {}
    for line in path.read_text().splitlines():
        checksum, name = line.split("  ", 1)
        relative = PurePosixPath(name)
        require(re.fullmatch(r"[0-9a-f]{64}", checksum) and not relative.is_absolute() and
                ".." not in relative.parts and name not in files, f"invalid manifest entry {line!r}")
        files[name] = checksum
    require(bool(files), f"empty file manifest {path}")
    return files


def verify_files(root, files):
    for name, checksum in files.items():
        path = (root / name).resolve()
        require(path.is_relative_to(root.resolve()) and path.is_file() and sha256(path) == checksum,
                f"file differs from manifest: {name}")


def environment():
    model = next((line.split(":", 1)[1].strip() for line in Path("/proc/cpuinfo").read_text().splitlines()
                  if line.startswith("model name")), platform.processor())
    return {"cpu_affinity": sorted(os.sched_getaffinity(0)), "cpu_model": model, "machine": platform.machine(),
            "kernel": platform.release(), "hostname": platform.node(),
            "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            "distribution": platform.freedesktop_os_release().get("PRETTY_NAME", "unknown"),
            "tool_path": os.environ.get("PATH", os.defpath), "python_version": platform.python_version(),
            "mem_total_kib": int(next(line.split()[1] for line in Path("/proc/meminfo").read_text().splitlines()
                                      if line.startswith("MemTotal:")))}


def pins():
    provider = settings(SOURCE / "deps/pg_duckdb.env")
    # Use the same versioned PostgreSQL pin selection as ordinary qualification.
    postgres = subprocess.check_output(["bash", "-c", 'unset PG18_SHA; source "$1" 18; printf "%s\n" "$source_sha"',
                                        "bash", str(SOURCE / ".github/scripts/ci-postgresql-pin.sh")], text=True).strip()
    return {"postgres_source": postgres, "pg_duckdb_source": provider["PG_DUCKDB_SHA"],
            "pg_duckdb_patch_tree": provider["PG_DUCKDB_QUALIFIED_TREE"], "duckdb_source": provider["DUCKDB_SHA"],
            "duckdb_archive_sha256": provider["DUCKDB_QUALIFIED_ARCHIVE_SHA256"]}


def run_environment(build, manifest, revision):
    # Do not inherit caller overrides for database connections, sample
    # counts, Python imports, compiler flags or instrumentation.
    env = {name: os.environ[name] for name in ("HOME", "USER", "LOGNAME", "SHELL") if name in os.environ}
    env["PATH"] = os.environ.get("PATH", os.defpath)
    prefix = build / "prefix"
    env.update(PG_CONFIG=str(prefix / "bin/pg_config"), PG_DUCKDB_SOURCE=str(build / "upstream/pg_duckdb-18"),
               PG_QI_BUILD_ID=revision, PG_QI_POSTGRES_BUILD_ID=manifest["postgres_build_identity"],
               PG_DUCKDB_CC=manifest["pg_duckdb_cc"], PG_DUCKDB_CXX=manifest["pg_duckdb_cxx"],
               LD_LIBRARY_PATH=str(prefix / "lib/postgresql") + ":" + str(prefix / "lib"),
               LC_ALL="C", TZ="UTC", PYTHONDONTWRITEBYTECODE="1", PYTHONOPTIMIZE="0", PG_QI_TESTING="0",
               GIT_TERMINAL_PROMPT="0", BETA_MEASURE="0")
    env.update(CONTROL_SETTINGS)
    return env


def verify_build(build, manifest, revision):
    require((build / "build.exit").read_text().strip() == "0", "candidate build did not finish successfully")
    require(manifest["pg_qi_revision"] == revision and manifest["postgres_version"] == "PostgreSQL 18.7" and
            manifest["sanitizer"] == "none" and "--enable-cassert" in manifest["postgres_configure"],
            "qualification requires the exact uninstrumented PostgreSQL 18.7 assertion build")
    require(all(manifest[key] == value for key, value in pins().items()), "candidate dependency pins differ")
    verify_files(SOURCE, sha_manifest(build / "sources.sha256"))
    verify_files(build, sha_manifest(build / "install.sha256"))
    require(set(binary_hashes(build / "install.sha256")) == REQUIRED_BINARIES,
            "installation identities must include stock pg_stat_statements and every pinned binary")
    pg_config = build / "prefix/bin/pg_config"
    configure = shlex.split(subprocess.check_output([str(pg_config), "--configure"], text=True))
    # The beta manifest normalises its original build prefix. A verified
    # installation can have been relocated without altering its binaries.
    normalised = ["--prefix=<build>/prefix" if option.startswith("--prefix=") and option.endswith("/prefix")
                  else option for option in configure]
    require(subprocess.check_output([str(pg_config), "--version"], text=True).strip() == manifest["postgres_version"] and
            normalised == shlex.split(manifest["postgres_configure"]),
            "actual PostgreSQL version or configure options differ")
    identity = subprocess.check_output(["bash", str(SOURCE / ".github/scripts/ci-postgres-build-id.sh"), "18",
                                        manifest["postgres_source"]], text=True,
                                       env={**os.environ, "PG_CONFIG": str(pg_config), "RUNNER_TEMP": str(build / "upstream")}).strip()
    require(identity == manifest["postgres_build_identity"], "actual PostgreSQL build identity differs")
    provider = build / "upstream/pg_duckdb-18"
    for directory, expression, expected in ((provider, "HEAD^{tree}", manifest["pg_duckdb_patch_tree"]),
                                             (provider / "third_party/duckdb", "HEAD", manifest["duckdb_source"])):
        actual = subprocess.check_output(["git", "-C", str(directory), "rev-parse", expression], text=True).strip()
        require(actual == expected, "private provider source tree differs from the frozen pin")
    subprocess.run(["git", "-C", str(provider), "diff", "--quiet", "HEAD", "--"], check=True)
    for compiler, version in ((manifest["pg_duckdb_cc"], manifest["pg_duckdb_cc_version"]),
                              (manifest["pg_duckdb_cxx"], manifest["pg_duckdb_cxx_version"])):
        actual = subprocess.check_output([compiler, "--version"], text=True).splitlines()[0]
        require(actual == version, "provider compiler differs from the recorded build")
    return binary_hashes(build / "install.sha256")


def verify_archive_sources(archive, files):
    observed = {}
    with tarfile.open(archive, "r|gz") as stream:
        for member in stream:
            if member.isfile():
                path = PurePosixPath(member.name)
                require(member.name not in observed and not path.is_absolute() and ".." not in path.parts,
                        "invalid or duplicate source archive entry")
                observed[member.name] = digest(stream.extractfile(member))
            else:
                require(member.isdir(), "unsupported source archive member type")
    # The ordinary beta build retains a manifest of its build/qualification
    # inputs. Also bind every regular file in the exact source archive.
    require(all(observed.get(name) == checksum for name, checksum in files.items()),
            "source archive and build source manifest differ")
    return observed


def freeze(args):
    build = args.build.resolve()
    archive = args.archive.resolve()
    directory = args.directory.resolve()
    require(re.fullmatch(r"[a-f0-9]{40}", args.tree), "expected full candidate tree identity")
    identity = archive_identity(archive, args.revision)
    require(not (SOURCE / ".git").exists(), "freeze from the verified exported source snapshot")
    manifest = settings(build / "manifest.txt")
    installed = verify_build(build, manifest, args.revision)
    archive_files = verify_archive_sources(archive, sha_manifest(build / "sources.sha256"))
    verify_files(SOURCE, archive_files)
    env = environment()
    require(env["machine"] == "x86_64" and len(env["cpu_affinity"]) >= 2, "unsupported measurement host")
    for command in ("bash", "make", "readelf", "rg", "sha256sum", "git"):
        require(shutil.which(command) is not None, f"missing required tool {command}")
    # PostgreSQL Unix socket paths have a fixed OS limit. Reserve room for
    # the fresh attempt, generated site directory, and nested point server.
    longest = directory / "attempts/top-off/perf/b.XXXXXX/points/socket/.s.PGSQL.5432"
    require(len(os.fsencode(str(longest))) < 108, "qualification directory is too long for PostgreSQL sockets")
    directory.mkdir(mode=0o700)
    inputs = directory / "inputs"
    inputs.mkdir(mode=0o700)
    shutil.copyfile(archive, inputs / "source.tar.gz")
    (inputs / "archive-files.sha256").write_text(''.join(f'{checksum}  {name}\n' for name, checksum in sorted(archive_files.items())))
    for name in ("manifest.txt", "install.sha256", "sources.sha256", "build.exit"):
        shutil.copyfile(build / name, inputs / name)
    for name in ("fit-protocol.txt", "point-reads.json"):
        shutil.copyfile(SITE_SOURCE / name, inputs / name)
    plan = {"schema": SCHEMA, "frozen_at_utc": now(), "revision": args.revision, "tree": args.tree,
            "source_archive": identity, "build_directory": str(build), "source_directory": str(SOURCE),
            "environment": env, "pins": pins(), "installed_binaries": installed,
            "input_hashes": {name: sha256(inputs / name) for name in INPUT_FILES},
            "profiles": list(PROFILES), "phases": list(PHASES), "attempts_per_profile": 1,
            "retry_policy": RETRY_POLICY,
            "continue_after": ["PASS", "PERFORMANCE_FAIL"], "disk_reserve_bytes": RESERVE_BYTES,
            "functional_prerequisite": FUNCTIONAL_PREREQUISITE,
            "control_settings": CONTROL_SETTINGS,
            "pairs": frozen_pairs(env["cpu_affinity"]), "point_spec": read_json(inputs / "point-reads.json"),
            "excluded_claims": list(EXCLUDED_CLAIMS)}
    write_new(directory / "plan.json", plan)
    checksum = sha256(directory / "plan.json")
    (directory / "plan.sha256").write_text(checksum + "\n")
    print(json.dumps({"plan": str(directory / "plan.json"), "sha256": checksum, "revision": args.revision,
                      "profiles": list(PROFILES), "pair_counts": {key: len(rows) for key, rows in plan["pairs"].items()}}))


def read_plan(directory, expected):
    require(re.fullmatch(r"[0-9a-f]{64}", expected), "expected SHA-256 from the prospectively frozen plan")
    require(sha256(directory / "plan.json") == expected and (directory / "plan.sha256").read_text().strip() == expected,
            "frozen plan checksum differs")
    plan = read_json(directory / "plan.json")
    require(plan["schema"] == SCHEMA and plan["profiles"] == list(PROFILES) and plan["phases"] == list(PHASES) and
            plan["attempts_per_profile"] == 1 and plan["continue_after"] == ["PASS", "PERFORMANCE_FAIL"] and
            plan["retry_policy"] == RETRY_POLICY and plan["excluded_claims"] == list(EXCLUDED_CLAIMS) and
            plan["functional_prerequisite"] == FUNCTIONAL_PREREQUISITE and plan["control_settings"] == CONTROL_SETTINGS and
            plan["disk_reserve_bytes"] == RESERVE_BYTES,
            "unsupported or altered qualification plan")
    require(plan["pairs"] == frozen_pairs(plan["environment"]["cpu_affinity"]), "frozen sample plan differs")
    inputs = directory / "inputs"
    require(set(plan["input_hashes"]) == set(INPUT_FILES), "incomplete frozen inputs")
    verify_files(inputs, plan["input_hashes"])
    require(archive_identity(inputs / "source.tar.gz", plan["revision"]) == plan["source_archive"],
            "candidate source archive differs")
    sources = verify_archive_sources(inputs / "source.tar.gz", sha_manifest(inputs / "sources.sha256"))
    require(sources == sha_manifest(inputs / "archive-files.sha256"), "full source archive manifest differs")
    verify_files(SOURCE, sources)
    require(plan["point_spec"] == read_json(inputs / "point-reads.json") and
            plan["pins"] == pins() and plan["installed_binaries"] == binary_hashes(inputs / "install.sha256"),
            "frozen pins, installed binaries or point limits differ")
    manifest = settings(inputs / "manifest.txt")
    require(re.fullmatch(r"[a-f0-9]{40}", plan["tree"]) and manifest["pg_qi_revision"] == plan["revision"] and
            manifest["postgres_version"] == "PostgreSQL 18.7" and manifest["sanitizer"] == "none" and
            "--enable-cassert" in manifest["postgres_configure"] and
            all(manifest[key] == value for key, value in plan["pins"].items()) and
            set(plan["installed_binaries"]) == REQUIRED_BINARIES and (inputs / "build.exit").read_text().strip() == "0",
            "frozen build identity differs")
    return plan


def preflight(directory, plan, check_space=True):
    require(environment() == plan["environment"], "execution environment differs from the frozen host and boot")
    require(str(SOURCE) == plan["source_directory"], "actual execution source path differs")
    require(read_json(directory / "plan.json") == plan and sha256(directory / "plan.json") ==
            (directory / "plan.sha256").read_text().strip(), "frozen plan changed during execution")
    verify_files(directory / "inputs", plan["input_hashes"])
    verify_files(SOURCE, sha_manifest(directory / "inputs/archive-files.sha256"))
    if check_space:
        require(shutil.disk_usage(directory).free >= plan["disk_reserve_bytes"], "insufficient declared disk reserve")
    build = Path(plan["build_directory"])
    manifest = settings(build / "manifest.txt")
    for name in ("manifest.txt", "install.sha256", "sources.sha256", "build.exit"):
        require(sha256(build / name) == plan["input_hashes"][name], f"installed build manifest changed: {name}")
    require(verify_build(build, manifest, plan["revision"]) == plan["installed_binaries"], "installed binary set changed")
    assert_no_live_clusters(directory)
    return build, run_environment(build, manifest, plan["revision"])


def assert_no_live_clusters(directory):
    for path in directory.rglob("postmaster.pid"):
        try:
            pid = int(path.read_text().splitlines()[0])
            cwd = Path(os.readlink(f"/proc/{pid}/cwd")).resolve()
        except (ValueError, IndexError, OSError):
            continue
        require(not cwd.is_relative_to(directory.resolve()), f"own postmaster still running: {path}")


def capture(argv, stdout, stderr, env):
    with stdout.open("xb") as output, stderr.open("xb") as errors:
        return subprocess.run(argv, env=env, stdout=output, stderr=errors).returncode


def functional(directory, build, env, revision):
    path = directory / "functional"
    code = capture(["bash", str(SOURCE / "scripts/beta/qualify.sh"), str(build), str(path), revision],
                   directory / "functional.stdout", directory / "functional.stderr", env)
    states = {name: (path / f"{name}.status").read_text().strip() if (path / f"{name}.status").is_file() else "NOT_RUN"
              for name in FUNCTIONAL_STATES}
    success = code == 0 and states == FUNCTIONAL_STATES
    result = {"status": "PASS" if success else "UNQUALIFIED_ERROR", "exit": code, "states": states}
    if not success:
        result["reason"] = "functional prerequisite did not pass; inspect retained logs before attributing the cause"
    write_new(directory / "functional-result.json", result)
    return result


def run_attempt(directory, plan, profile, build, env):
    attempt = directory / "attempts" / profile
    attempt.mkdir(mode=0o700)
    write_new(attempt / "start.json", {"profile": profile, "attempt": 1, "started_at_utc": now(),
                                       "plan_sha256": sha256(directory / "plan.json"), "revision": plan["revision"]})
    track, planning = profile.split("-")
    prepare_exit = None
    run_exit = None
    relative = None
    try:
        prepare_exit = capture(["bash", str(SITE_SOURCE / "prepare.sh"), str(build / "prefix"), env["PG_DUCKDB_SOURCE"],
                                str(attempt), track, planning], attempt / "prepare.stdout", attempt / "prepare.log", env)
        write_new(attempt / "prepare-exit.json", {"exit": prepare_exit, "utc": now()})
        if prepare_exit == 0:
            site = Path((attempt / "prepare.stdout").read_text().strip()).resolve()
            require(site.is_relative_to(attempt.resolve()) and site.is_dir(),
                    "prepare produced an unrecognized measurement directory")
            relative = str(site.relative_to(attempt.resolve()))
            write_new(attempt / "site.json", {"relative": relative})
            run_exit = capture(["bash", str(site / "run-all.sh")], attempt / "run.stdout", attempt / "run.stderr", env)
            write_new(attempt / "run-exit.json", {"exit": run_exit, "utc": now()})
        result = inspect_attempt(SOURCE, attempt, plan, profile, prepare_exit, run_exit, relative)
        assert_no_live_clusters(attempt)
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as error:
        result = {"profile": profile, "status": "UNQUALIFIED_ERROR", "prepare_exit": prepare_exit, "run_exit": run_exit,
                  "site": relative, "reason": str(error), "inspection_error": True}
    result.update(attempt=1, finished_at_utc=now())
    write_new(attempt / "result.json", result)
    print(profile, result["status"], result["reason"], flush=True)
    return result


def overall(results, functional_result):
    states = [result["status"] for result in results.values()]
    if functional_result["status"] == "PASS" and all(state == "PASS" for state in states):
        return "PASS"
    if functional_result["status"] == "GATE_FAIL" or any(state in ("PERFORMANCE_FAIL", "GATE_FAIL") for state in states):
        return "FAIL"
    return "UNQUALIFIED"


def process_start_ticks(pid):
    # Field 22 in Linux /proc/<pid>/stat, after the parenthesized comm field.
    return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]


def run(args):
    directory = args.directory.resolve()
    plan = read_plan(directory, args.plan_sha256)
    # Even an interrupted or invalid execution remains attached to this plan.
    # This exclusive marker prevents a repeated execution from masking it.
    write_new(directory / "run-start.json", {"utc": now(), "plan_sha256": args.plan_sha256, "revision": plan["revision"],
                                            "pid": os.getpid(), "start_ticks": process_start_ticks(os.getpid()),
                                            "boot_id": plan["environment"]["boot_id"]})
    (directory / "attempts").mkdir(mode=0o700)
    results = {profile: {"profile": profile, "status": "NOT_RUN", "attempt": 0,
                         "reason": "earlier gate did not permit execution"} for profile in PROFILES}
    functional_result = {"status": "NOT_RUN"}
    problem = None
    try:
        build, env = preflight(directory, plan)
        functional_result = {"status": "UNQUALIFIED_ERROR", "reason": "functional execution lacks a terminal result"}
        functional_result = functional(directory, build, env, plan["revision"])
        if functional_result["status"] == "PASS":
            for profile in PROFILES:
                try:
                    build, env = preflight(directory, plan)
                except (ValueError, OSError, subprocess.SubprocessError) as error:
                    results[profile] = {"profile": profile, "status": "INFRA_INVALID", "attempt": 0,
                                        "reason": f"documented pre-attempt environment or identity check: {error}"}
                    break
                results[profile] = run_attempt(directory, plan, profile, build, env)
                if results[profile]["status"] not in plan["continue_after"]:
                    break
        # A changed installation or a surviving server invalidates any
        # candidate-wide PASS, including a failure in the last profile.
        preflight(directory, plan, check_space=False)
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as error:
        problem = str(error)
        if functional_result["status"] == "NOT_RUN":
            functional_result = {"status": "INFRA_INVALID", "reason": problem}
        print("Qualification stopped:", problem, file=sys.stderr, flush=True)
    state = overall(results, functional_result)
    if problem and state == "PASS":
        state = "UNQUALIFIED"
    summary = {"schema": SCHEMA, "revision": plan["revision"], "plan_sha256": args.plan_sha256,
               "finished_at_utc": now(), "status": state, "functional": functional_result,
               "profiles": results, "error": problem}
    write_new(directory / "result.json", summary)
    print(json.dumps({"status": state, "profiles": {key: value["status"] for key, value in results.items()}}))
    return 0 if state == "PASS" else 1 if state == "FAIL" else 2


def evidence_paths(directory):
    """Retain raw outputs including failure logs and partial samples; exclude only bulk working data."""
    selected, excluded = [], []
    for current, dirs, names in os.walk(directory, followlinks=False):
        parent = Path(current)
        if "PG_VERSION" in names:
            excluded.append({"path": str(parent.relative_to(directory)), "reason": "original PostgreSQL working data retained"})
            dirs[:] = []
            continue
        for name in list(dirs):
            path = parent / name
            reason = None
            if path.is_symlink():
                reason = "symlink to original working data or installation"
            elif name.startswith("replacement."):
                reason = "duplicate replacement installation; component hashes and actual variant retained"
            elif parent.name == "variant" and name in ("src", "include", "sql", "third_party", ".git"):
                reason = "variant build tree; attestation diff, built library and build evidence retained"
            if reason:
                dirs.remove(name)
                excluded.append({"path": str(path.relative_to(directory)), "reason": reason})
        for name in names:
            path = parent / name
            relative = str(path.relative_to(directory))
            if path.is_symlink() or not path.is_file() or path.suffix in (".o", ".bc"):
                excluded.append({"path": relative, "reason": "symlink, special file or compilation intermediate retained in original"})
            else:
                selected.append(relative)
    return sorted(selected), excluded


def bundle(args):
    directory = args.directory.resolve()
    plan = read_plan(directory, args.plan_sha256)
    owner = read_json(directory / "run-start.json")
    require(owner["plan_sha256"] == args.plan_sha256 and owner["revision"] == plan["revision"], "invalid run owner")
    if owner["boot_id"] == environment()["boot_id"]:
        try:
            running_ticks = process_start_ticks(owner["pid"])
        except FileNotFoundError:
            running_ticks = None
        require(running_ticks != owner["start_ticks"], "qualification process is still running")
    assert_no_live_clusters(directory)
    terminal = (directory / "result.json").is_file()
    attempt_root = directory / "attempts"
    attempts = sorted(path.name for path in attempt_root.iterdir() if path.is_dir()) if attempt_root.exists() else []
    require(set(attempts) <= set(PROFILES), "unplanned attempt directories")
    output = args.output.resolve()
    require(not output.is_relative_to(directory), "bundle destination must be separate from the original run")
    selected, excluded = evidence_paths(directory)
    output.mkdir(mode=0o700)
    entries = {}
    for name in selected:
        src, dst = directory / name, output / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        digest_before = sha256(src)
        shutil.copyfile(src, dst)
        require(sha256(dst) == digest_before and sha256(src) == digest_before, f"changed evidence file {name}")
        entries[name] = {"sha256": digest_before, "bytes": dst.stat().st_size}
    manifest = {"schema": SCHEMA, "revision": plan["revision"], "plan_sha256": args.plan_sha256,
                "files": entries, "excluded_working_files": excluded, "terminal_summary": terminal,
                "attempt_directories": attempts}
    write_new(output / "evidence-manifest.json", manifest)
    print(json.dumps({"files": len(entries), "manifest_sha256": sha256(output / "evidence-manifest.json"),
                      "bytes": sum(item["bytes"] for item in entries.values())}))


def claim_matrix(verified):
    """Publishable result text containing identities and outcomes, no internal paths."""
    environment = verified["environment"]
    lines = ["# PQ-102 monitored qualification result", "",
             f"Measured source `{verified['revision']}` (tree `{verified['tree']}`).",
             f"Frozen plan SHA-256 `{verified['plan_sha256']}` and evidence manifest SHA-256 "
             f"`{verified['manifest_sha256']}`.", "",
             f"PostgreSQL 18.7 assertion build, provider source `{verified['pins']['pg_duckdb_source']}` "
             f"with patch tree `{verified['pins']['pg_duckdb_patch_tree']}`, DuckDB source "
             f"`{verified['pins']['duckdb_source']}`. Hardware context: {environment['machine']}, "
             f"{environment['cpu_model']}, {len(environment['cpu_affinity'])} available backend CPUs.", "",
             f"Functional prerequisite: **{verified['functional']['status']}**. "
             f"Overall four-profile qualification: **{verified['status']}**.", "",
             "Each profile has one planned attempt. Only a complete, verified passing attempt supports a "
             "qualified profile in this exact bounded reference context.", "",
             "| Profile | Attempts | Terminal status | Fit/validation/confirmation pairs | Confirmation interval hits | "
             "Worst upper median ratio | Point-read gate | Seal controls |",
             "|---|---:|---|---|---:|---:|---|---|"]
    for profile in PROFILES:
        item = verified["profiles"][profile]
        pairs = item.get("pairs", {})
        counts = "/".join(str(pairs.get(phase, "—")) for phase in ("training", "validation", "confirmation"))
        ratio = f"{item['max_upper_ratio']:.6f}" if "max_upper_ratio" in item else "—"
        points = "PASS" if item.get("points", {}).get("passed") is True else "FAIL" if "points" in item else "NOT_RUN"
        lines.append(f"| `{profile}` | {item['attempt']} | {item['status']} | {counts} | "
                     f"{item.get('confirmation_hits', '—')} | {ratio} | {points} | {item.get('seal_controls', 'NOT_RUN')} |")
    lines.extend(["", "Failed or incomplete profiles remain unqualified. The raw failure evidence and every "
                  "original attempt are kept with the candidate. A new performance attempt cannot replace a "
                  "valid failure in this plan.", ""])
    for profile in PROFILES:
        item = verified["profiles"][profile]
        if item["status"] == "PERFORMANCE_FAIL":
            phase = item.get("failed_phase", "unknown")
            lines.append(f"- `{profile}` failed the predeclared {phase} timing gate.")
        elif item["status"] != "PASS":
            lines.append(f"- `{profile}` is {item['status']} and has no qualified claim.")
    if len(environment["cpu_affinity"]) <= 4:
        lines.append("- Four-session fitted windows are excluded by the existing spare-CPU rule; the runtime capacity gate remains required.")
    lines.extend(["", "The unmonitored configuration, QIB-06 and TAOBench are outside this run's measured claim. "
                  "Previously accepted evidence remains specific to its original revision and configuration. "
                  "No general workload, total stock PostgreSQL overhead, release or production-readiness claim follows from this protocol.", ""])
    return "\n".join(lines)


def verify(args):
    directory = args.directory.resolve()
    manifest_file = directory / "evidence-manifest.json"
    require(sha256(manifest_file) == args.manifest_sha256, "evidence manifest differs from the retained checksum")
    manifest = read_json(manifest_file)
    plan = read_plan(directory, args.plan_sha256)
    require(manifest["schema"] == SCHEMA and manifest["revision"] == plan["revision"] and manifest["plan_sha256"] == args.plan_sha256,
            "bundle belongs to a different candidate or plan")
    actual_files = {str(path.relative_to(directory)) for path in directory.rglob("*") if path.is_file()}
    require(actual_files == set(manifest["files"]) | {"evidence-manifest.json"}, "bundle has missing or extra files")
    verify_files(directory, {name: value["sha256"] for name, value in manifest["files"].items()})
    require(all((directory / name).stat().st_size == value["bytes"] for name, value in manifest["files"].items()),
            "manifest size differs")
    owner = read_json(directory / "run-start.json")
    require(owner["plan_sha256"] == args.plan_sha256 and owner["revision"] == plan["revision"] and
            owner["boot_id"] == plan["environment"]["boot_id"], "run owner differs from the frozen plan")
    directories = sorted(path.name for path in (directory / "attempts").iterdir() if path.is_dir()) if (directory / "attempts").exists() else []
    require(directories == manifest["attempt_directories"] and set(directories) <= set(PROFILES), "attempt inventory differs")
    require(manifest["terminal_summary"] == (directory / "result.json").is_file(), "terminal summary availability differs")
    if not manifest["terminal_summary"]:
        print(json.dumps({"revision": plan["revision"], "plan_sha256": args.plan_sha256, "status": "UNQUALIFIED",
                          "reason": "interrupted run with no terminal summary; all retained attempts are unqualified",
                          "attempt_directories": directories, "manifest_sha256": args.manifest_sha256}, indent=2))
        return 0
    summary = read_json(directory / "result.json")
    require(summary["schema"] == SCHEMA and summary["revision"] == plan["revision"] and summary["plan_sha256"] == args.plan_sha256 and
            list(sorted(summary["profiles"])) == sorted(PROFILES), "terminal result differs from the frozen plan")
    result = {}
    stopped = summary["functional"]["status"] != "PASS"
    for profile in PROFILES:
        recorded = summary["profiles"][profile]
        require(recorded["profile"] == profile and recorded["status"] in OUTCOMES, "invalid profile outcome")
        attempt = directory / "attempts" / profile
        require(not stopped or (recorded["attempt"] == 0 and recorded["status"] == "NOT_RUN"),
                "attempt was executed after a stopping gate")
        if recorded["attempt"] == 0:
            require(not attempt.exists() and recorded["status"] in ("INFRA_INVALID", "NOT_RUN"),
                    "an excluded profile has actual attempt evidence")
        else:
            require(recorded["attempt"] == 1 and read_json(attempt / "result.json") == recorded,
                    "attempt is missing or differs from its single recorded result")
            start = read_json(attempt / "start.json")
            require(start["attempt"] == 1 and start["profile"] == profile and start["revision"] == plan["revision"] and
                    start["plan_sha256"] == args.plan_sha256, "attempt start belongs to another plan")
            if recorded["prepare_exit"] is not None:
                require(read_json(attempt / "prepare-exit.json")["exit"] == recorded["prepare_exit"], "prepare exit differs")
            else:
                require(recorded.get("inspection_error"), "missing preparation terminal receipt")
            if recorded["run_exit"] is not None:
                require(read_json(attempt / "run-exit.json")["exit"] == recorded["run_exit"] and
                        read_json(attempt / "site.json")["relative"] == recorded["site"], "run exit or actual site differs")
            if not recorded.get("inspection_error"):
                actual = inspect_attempt(SOURCE, attempt, plan, profile, recorded["prepare_exit"], recorded["run_exit"], recorded["site"])
                require(actual == {key: value for key, value in recorded.items() if key not in ("attempt", "finished_at_utc")},
                        f"{profile}: independent readback differs from the terminal attempt result")
            else:
                require(recorded["status"] == "UNQUALIFIED_ERROR", "an inspection error cannot qualify a profile")
        result[profile] = recorded
        stopped = recorded["status"] not in plan["continue_after"]
    expected_status = overall(result, summary["functional"])
    if summary["error"] and expected_status == "PASS":
        expected_status = "UNQUALIFIED"
    require(summary["status"] == expected_status, "overall qualification result differs")
    if (directory / "functional-result.json").is_file():
        require(read_json(directory / "functional-result.json") == summary["functional"], "functional terminal receipt differs")
    if summary["functional"]["status"] == "PASS":
        require((directory / "functional-result.json").is_file() and summary["functional"]["exit"] == 0 and
                summary["functional"]["states"] == FUNCTIONAL_STATES and
                (directory / "functional/qualification.exit").read_text().strip() == "0" and
                (directory / "functional/inputs.log").is_file() and
                sha256(directory / "functional/manifest.txt") == plan["input_hashes"]["manifest.txt"] and
                (directory / "functional/result.txt").read_text().strip() == f"Qualified beta PASS {plan['revision']}" and
                all((directory / "functional" / f"{name}.status").read_text().strip() == state
                    for name, state in FUNCTIONAL_STATES.items()), "functional qualification evidence differs")
    verified = {"revision": plan["revision"], "tree": plan["tree"], "plan_sha256": args.plan_sha256,
                "manifest_sha256": args.manifest_sha256, "status": summary["status"], "functional": summary["functional"],
                "profiles": result, "environment": {key: plan["environment"][key] for key in ("cpu_affinity", "cpu_model", "machine", "kernel", "distribution")},
                "pins": plan["pins"], "excluded_claims": plan["excluded_claims"]}
    if summary["error"]:
        verified["candidate_integrity_error"] = True
    if args.claims is not None:
        require(not summary["error"], "an integrity error prevents generating a candidate qualification claim")
        require(not args.claims.resolve().is_relative_to(directory), "write the derived claim matrix outside the verified bundle")
        with args.claims.open("x") as output:
            output.write(claim_matrix(verified))
    print(json.dumps(verified, indent=2, sort_keys=True))
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    freeze_parser = sub.add_parser("freeze", help="freeze the plan before execution")
    freeze_parser.add_argument("--build", type=Path, required=True)
    freeze_parser.add_argument("--archive", type=Path, required=True)
    freeze_parser.add_argument("--revision", required=True)
    freeze_parser.add_argument("--tree", required=True)
    freeze_parser.add_argument("--directory", type=Path, required=True)
    freeze_parser.set_defaults(function=freeze)
    for action, function in (("run", run), ("bundle", bundle), ("verify", verify)):
        command = sub.add_parser(action)
        command.add_argument("--directory", type=Path, required=True)
        command.add_argument("--plan-sha256", required=True)
        if action == "bundle":
            command.add_argument("--output", type=Path, required=True)
        if action == "verify":
            command.add_argument("--manifest-sha256", required=True)
            command.add_argument("--claims", type=Path, help="write a new publishable claim matrix")
        command.set_defaults(function=function)
    args = parser.parse_args()
    try:
        return args.function(args) or 0
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as error:
        print(f"Qualification {args.action} failed: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
