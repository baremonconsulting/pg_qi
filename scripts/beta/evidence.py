#!/usr/bin/env python3
"""Collect and check evidence for an exact beta source archive."""

import argparse
import gzip
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from contextlib import contextmanager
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

MEASUREMENT_SEAL_FILES = (
    "seal-binding.json", "site-binding.h", "seal-probe.txt", "prepared-seal.sha256",
    "comparison-heap-proof.sql", "seal-catalog.sql", "seal-identity.sql",
    "lifecycle-seal-ready.txt", "training-seal-ready.txt", "validation-seal-ready.txt",
    "confirmation-seal-ready.txt", "instances-seal-ready.txt", "gates-seal-ready.txt",
    "control-before-seal-ready.txt", "replaced-seal-ready.txt", "control-after-seal-ready.txt",
    "points-seal-ready.txt", "seal-check/seal-check-report.json",
    "seal-check/data-before-ready.txt", "seal-check/data-restart-ready.txt",
    "seal-check/stats-before-ready.txt", "seal-check/stats-restart-ready.txt",
    "seal-check/new-seal-ready.txt", "seal-check/original-heap.sha256",
    "seal-check/stats-heap.sha256", "seal-check/data-heap.sha256", "seal-check/original-heap-after.txt",
    "seal-check/new-site/seal-binding.json", "seal-check/new-site/site-binding.h",
    "seal-check/new-site/seal-probe.txt", "seal-check/new-site/seal-catalog.sql",
    "seal-check/new-site/seal-identity.sql", "seal-check/new-site/comparison-heap-proof.sql",
    "seal-check/new-site/windows.h", "seal-check/new-site/binaries.sha256",
)

SEAL_RESERVATION_FILES = (
    "seal-check/reservation-error-ready.txt", "seal-check/reservation-terminated-ready.txt", "seal-check/reservation-revoked-ready.txt",
    "seal-check/reservation-error-postmaster.log", "seal-check/reservation-terminated-postmaster.log",
    "seal-check/reservation-revoked-postmaster.log",
    "seal-check/reservation-site/binaries.sha256",
)
SEAL_RESERVATION_SOURCES = {
    "qi_measured_site_original.c": "tools/phase7/select_site/qi_measured_site.c",
    "qi_measured_site.c": "tests/phase7/select_carrier/site_seal_callback_control.c",
    "site_measurement_seal.h": "tools/phase7/select_site/site_measurement_seal.h",
}

# The new grouped measurement is a separate family, not a replacement for the
# scalar workload. Its presence in the exact source archive fixes the evidence
# contract; old scalar archives remain independently replayable.
WORKLOAD_COMMON = {name: "tools/phase7/select_site/" + name for name in (
    "measure.py", "measurement_plan.py", "fit.py", "report.py", "Makefile", "qi_measured_site.c", "site_affinity.h",
    "site_scope.h", "fixture-windows.h", "run.sh", "site_measurement_seal.h", "seal_binding.py", "check-identity.py",
    "check-identity.sh", "check-seal.sh", "fit-protocol.txt", "run-all.sh", "margin_evidence.py", "session_load.py",
    "gates.py", "check-lifecycle.sh", "check-instances.sh", "check-replacement.sh", "check-gates.sh", "check-pgss.sh",
    "point-reads.sh", "point-reads.py", "point-reads.json", "wait-seal.sh", "stop-sealed.sh", "check-server-log.sh",
)}
WORKLOAD_COMMON["grouped_subject.py"] = "tests/phase7/select_carrier/grouped_subject.py"
REPLAY_SOURCES = tuple(WORKLOAD_COMMON[name] for name in (
    "fit.py", "report.py", "measurement_plan.py", "margin_evidence.py", "seal_binding.py", "point-reads.json"))
WORKLOAD_FAMILY = {
    "triple": {"fixture.sql": "comparison-heap.sql", "comparison-heap-proof.sql": "comparison-heap-proof.sql",
               "seal-catalog.sql": "seal-catalog.sql", "seal-identity.sql": "seal-identity.sql", "cache-files.sql": "cache-files.sql"},
    "grouped": {"fixture.sql": "grouped-heap.sql", "comparison-heap-proof.sql": "grouped-heap-proof.sql",
                "seal-catalog.sql": "grouped-seal-catalog.sql", "seal-identity.sql": "grouped-seal-identity.sql",
                "cache-files.sql": "grouped-cache-files.sql"},
}
WORKLOAD_FILES = ("family.txt", "prepared-workload.sha256", "confirmation-calibration.sha256", *WORKLOAD_COMMON,
                  *WORKLOAD_FAMILY["triple"])
GROUPED_SEAL_FILES = ("seal-check/new-site/family.txt", "seal-check/new-site/fixture.sql", "seal-check/new-site/grouped_subject.py")
GROUPED_IDENTITY_FILES = (
    "qi_measured_site.so", "identity-fitted/inputs.txt", "identity-fitted/identity-report.json",
    "identity-fitted/expired/qi_measured_site.so", "identity-fitted/expired/build_ids.h", "identity-fitted/expired/windows.h",
    "identity-fitted/expired/site-binding.h", "identity-fitted/expired/build.sha256", "identity-fitted/expired/expiry.diff",
    *(f"identity-fitted/{phase}{suffix}" for phase in ("valid-before", "expired", "valid-after")
      for suffix in (".json", "-module.sha256", "-seal-ready.txt")),
)


# Additional current-CI evidence.  Historical release records retain their
# original schema and required file set.
CI_FUNCTIONAL_FILES = ("inputs.log", "install.log", "carrier.log", "provider.log", "qualified.log", "pgss.log")
CI_MEASUREMENT_FILES = ("qualification-phases.tsv", "revisions.txt", "build_ids.h", "prepared-binaries.sha256",
                        "fixture-windows.h", "fit-outcome.json", "confirmation-outcome.json", "point-reads.json",
                        "training-progress.jsonl", "validation-progress.jsonl", "confirmation-progress.jsonl")
CI_DIFFERENTIAL_FILES = ("exit.txt", "inputs.log", "binaries.sha256", "postmaster.log", "cleanup.log",
                         "seal-ready.txt", "corpus.json", "cases.jsonl", "report.json")
MEASUREMENT_ATTEMPT_FILES = ("measurement-progress.jsonl", "samples.json", "native-witness.json",
                             "bench/initdb.log", "bench/setup.log", "bench/setup-postmaster.log", "bench/cleanup.log",
                             "variant/build.log", "variant/attestation-change.diff", "variant/engine.sha256",
                             "variant/engine-verified.txt", "variant/binaries.sha256", "seal-check/new-site/build.log",
                             "seal-check/reservation-site/build.log", "identity-fitted/expired/build.log")
CI_GATES = ("functional", "measured", "differential")


def archive_needs_measurement_seal(path):
    with tarfile.open(path, "r:gz") as archive:
        return any(member.name == "tools/phase7/select_site/site_measurement_seal.h" or
                   member.name.endswith("/tools/phase7/select_site/site_measurement_seal.h")
                   for member in archive)


def archive_reservation_sources(path):
    """Require controls for archives that include the test-only site source."""
    found = {}
    with tarfile.open(path, "r:gz") as archive:
        for member in archive:
            for name, relative in SEAL_RESERVATION_SOURCES.items():
                if member.name == relative or member.name.endswith("/" + relative):
                    if name in found or not member.isfile():
                        raise ValueError("invalid measured seal reservation source archive")
                    with archive.extractfile(member) as stream:
                        found[name] = digest(stream)
    if "qi_measured_site.c" not in found:
        return None
    if set(found) != set(SEAL_RESERVATION_SOURCES):
        raise ValueError("incomplete measured seal reservation source archive")
    return found


def archive_workload_sources(path):
    """The exact source determines both required measurement families."""
    maps = {family: {**WORKLOAD_COMMON, **{name: "tools/phase7/select_site/" + source
                                         for name, source in special.items()}}
            for family, special in WORKLOAD_FAMILY.items()}
    wanted = {name for mapping in maps.values() for name in mapping.values()}
    found = {}
    marker = maps["grouped"]["comparison-heap-proof.sql"]
    with tarfile.open(path, "r:gz") as archive:
        for member in archive:
            for relative in wanted:
                if member.name == relative or member.name.endswith("/" + relative):
                    if relative in found or not member.isfile():
                        raise ValueError("invalid measured-family source archive")
                    with archive.extractfile(member) as stream:
                        found[relative] = digest(stream)
                    break
    if marker not in found:
        return None
    if found.keys() != wanted:
        raise ValueError("incomplete exact measured-family source archive")
    return {family: {name: found[source] for name, source in mapping.items()} for family, mapping in maps.items()}


def verify_workload_sources(directory, family, expected):
    observed = {}
    for line in (directory / "prepared-workload.sha256").read_text().splitlines():
        checksum, name = line.split("  ", 1)
        if name in observed or name not in {*expected, "family.txt"} or sha256(directory / name) != checksum:
            raise ValueError("prepared workload differs from its manifest")
        observed[name] = checksum
    if (observed.keys() != {*expected, "family.txt"} or (directory / "family.txt").read_text() != family + "\n" or
            any(observed[name] != checksum for name, checksum in expected.items())):
        raise ValueError("prepared workload differs from the exact archived family")


@contextmanager
def historical_replay_source(archive_path, revision, source):
    """Use exact historical decision code from a matching checkout or local Git object."""
    archived = {}
    with tarfile.open(archive_path, "r:gz") as archive:
        for member in archive:
            for name in REPLAY_SOURCES:
                if member.name == name or member.name.endswith("/" + name):
                    if name in archived or not member.isfile():
                        raise ValueError("invalid historical replay source archive")
                    with archive.extractfile(member) as stream:
                        archived[name] = digest(stream)
    if set(archived) != set(REPLAY_SOURCES):
        raise ValueError("incomplete historical replay source archive")
    if all((source / name).is_file() and sha256(source / name) == checksum for name, checksum in archived.items()):
        yield source
        return
    # Never run code merely because it was supplied inside an evidence archive.
    # Retrieve the exact revision from the local repository and compare bytes.
    with tempfile.TemporaryDirectory(prefix="pgqi-historical-replay-") as temporary:
        replay = Path(temporary)
        for name, checksum in archived.items():
            try:
                content = subprocess.run(["git", "-C", str(source), "show", f"{revision}:{name}"],
                                         check=True, capture_output=True).stdout
            except (OSError, subprocess.CalledProcessError) as error:
                raise ValueError("historical CI evidence requires the exact source checkout or local Git revision") from error
            if hashlib.sha256(content).hexdigest() != checksum:
                raise ValueError(f"historical replay source differs from the local Git revision: {name}")
            target = replay / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        yield replay


def read_measured_seal(directory):
    binding = json.loads((directory / "seal-binding.json").read_text())
    claimed = binding.pop("binding_sha256")
    calculated = hashlib.sha256(json.dumps(binding, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    from tools.phase7.select_site.seal_binding import binding_family
    family = binding_family(binding)
    if claimed != calculated or binding.get("logical_rows") != 2100000:
        raise ValueError("invalid measured data seal identity")
    for field in ("heap_sha256", "catalog_sha256", "logical_query_sha256", "catalog_query_sha256"):
        if not re.fullmatch(r"[0-9a-f]{64}", binding.get(field, "")):
            raise ValueError(f"invalid measured data seal {field}")
    if (binding["logical_query_sha256"] != sha256(directory / "comparison-heap-proof.sql") or
            binding["catalog_query_sha256"] != sha256(directory / "seal-catalog.sql")):
        raise ValueError("measured data seal query differs from its manifest")
    if family == "grouped":
        if ((directory / "family.txt").read_text() != "grouped\n" or
                binding["fixture_sha256"] != sha256(directory / "fixture.sql") or
                binding["identity_query_sha256"] != sha256(directory / "seal-identity.sql") or
                binding["subject_sha256"] != sha256(directory / "grouped_subject.py")):
            raise ValueError("grouped seal differs from its exact fixture or query identity")
    fields = ("system_identifier", "timeline", "database", "relation", "tablespace", "filenumber", "heap_bytes", "block_size")
    if any(type(binding.get(field)) is not int or binding[field] <= 0 for field in fields + ("blocks",)):
        raise ValueError("invalid measured heap identity")
    if binding["blocks"] * binding["block_size"] != binding["heap_bytes"]:
        raise ValueError("invalid measured heap size")
    probe = (directory / "seal-probe.txt").read_text().splitlines()
    identity = "|".join(str(binding[field]) for field in fields + ("relation_path",))
    if probe != ["t", binding["catalog_sha256"], identity]:
        raise ValueError("missing independent logical, catalogue or heap identity proof")
    header = (directory / "site-binding.h").read_text()
    expected_header = [f'#define SITE_SEAL_ID "{claimed}"',
                       f'#define SITE_SEAL_CATALOG "{binding["catalog_sha256"]}"']
    for field in ("system_identifier", "heap_bytes"):
        expected_header.append(f"#define SITE_SEAL_{field.upper()} UINT64CONST({binding[field]})")
    for field in ("timeline", "database", "relation", "tablespace", "filenumber", "blocks", "block_size"):
        expected_header.append(f"#define SITE_SEAL_{field.upper()} {binding[field]}U")
    digest_bytes = ", ".join(f"0x{byte:02x}" for byte in bytes.fromhex(binding["heap_sha256"]))
    expected_header.append(f"static const uint8 site_seal_heap_digest[] = {{{digest_bytes}}};")
    query = "static const char site_seal_catalog_query[] =\n" + "".join(
        f"\t{json.dumps(line)}\n" for line in (directory / "seal-catalog.sql").read_text().splitlines(keepends=True)) + ";\n"
    if not all(line in header.splitlines() for line in expected_header) or query not in header:
        raise ValueError("measured site header differs from the independent data and statistics seal")
    return {**binding, "binding_sha256": claimed}


def verify_seal_receipt(record, selected, reason=None, family="triple"):
    receipt = record["receipt"]
    result = record["result"]
    engine = "duckdb" if selected else "postgresql"
    if family == "grouped":
        from tools.phase7.select_site.measurement_plan import expected_grouped_descriptor
        shape = (type(result.get("row_count")) is int and 1 <= result["row_count"] <= 65537 and
                 result.get("types") == expected_grouped_descriptor() and result.get("transaction") in ("I", "T") and
                 result.get("command_tag") == f"SELECT {result['row_count']}")
    else:
        shape = result.get("row_count") == 1 and bool(result.get("types"))
    no_carrier = (family == "grouped" and not selected and reason is None and
                  record.get("uncalibrated_receipt") == "not_observed;reason=uncalibrated;engine=postgresql" and
                  receipt == {"engine": "postgresql", "reason": "uncalibrated"})
    if (receipt.get("engine") != engine or (not no_carrier and receipt.get("provider_scans") != ("1" if selected else "0")) or
            (reason is not None and receipt.get("reason") != reason) or
            result != record.get("native_result") or result.get("sqlstate") != "00000" or
            not shape or
            not re.fullmatch(r"[0-9a-f]{64}", result.get("rows_sha256", ""))):
        raise ValueError("measured data seal receipt or native parity failed")
    if selected and any(receipt.get(gate) != "pass" for gate in ("eligible", "safe", "beneficial")):
        raise ValueError("measured data seal positive receipt missed a qualification gate")


def verify_reservation_controls(directory, binding, checks, expected_sources):
    names = {"reservation-error", "reservation-terminated", "reservation-revoked"}
    if expected_sources is None and names.isdisjoint(checks):
        return
    if not names <= checks.keys() or any(not (directory / name).is_file() for name in SEAL_RESERVATION_FILES):
        raise ValueError("missing measured seal reservation controls")
    failed = checks["reservation-error"]
    if (failed["error"] != {"sqlstate": "57014", "transaction": "E", "row_count": 0} or
            failed["capacity_after_rollback"] != "free"):
        raise ValueError("measured seal reservation error did not release its capacity")
    recovery = failed["same_backend_recovery"]
    family = binding.get("family", "triple")
    verify_seal_receipt(recovery, True, "selected", family)
    if recovery["result"]["transaction"] != "T":
        raise ValueError("measured seal reservation did not recover in the same backend")
    terminated = checks["reservation-terminated"]
    if (terminated["terminated"] is not True or terminated["capacity_after_exit"] != "free" or
            terminated["seal_after_exit"] != binding["binding_sha256"]):
        raise ValueError("measured seal reservation did not recover from backend exit")
    for form in ("analytic_literal", "analytic_bind"):
        verify_seal_receipt(terminated["recovery"][form], True, "selected", family)
    revoked = checks["reservation-revoked"]
    verify_seal_receipt(revoked, False, "stats_unconfident", family)
    if (revoked["capacity_after_refusal"] != "free" or revoked["result"]["transaction"] != "T" or
            revoked["locked_after_revocation"] != {"heap_update": "55P03", "analyze": "55P03", "create_index": "55P03"}):
        raise ValueError("measured seal revocation did not preserve the reserved read protection")
    root = directory / "seal-check"
    for name in names:
        if f"pg_qi measured seal ready: {binding['binding_sha256']}" not in (root / f"{name}-ready.txt").read_text():
            raise ValueError(f"missing measured seal for {name}")
    markers = {"reservation-error": "measured seal reservation control: injected error",
               "reservation-terminated": "measured seal reservation control: waiting for backend termination",
               "reservation-revoked": "measured seal reservation control: waiting for revocation"}
    if any(marker not in (root / f"{name}-postmaster.log").read_text() for name, marker in markers.items()):
        raise ValueError("measured seal reservation control did not reach its declared proof boundary")
    binaries = {}
    for line in (root / "reservation-site/binaries.sha256").read_text().splitlines():
        digest, path = line.split(None, 1)
        name = Path(path).name
        if name in binaries or not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ValueError("invalid measured seal reservation control identity")
        binaries[name] = digest
    if set(binaries) != set(SEAL_RESERVATION_SOURCES) | {"qi_measured_site.so"}:
        raise ValueError("incomplete measured seal reservation control identity")
    if expected_sources is not None and any(binaries[name] != checksum for name, checksum in expected_sources.items()):
        raise ValueError("measured seal reservation control differs from the exact source")


def verify_seal_controls(directory, binding, calibration, reservation_sources=None):
    root = directory / "seal-check"
    checks = json.loads((root / "seal-check-report.json").read_text())
    expected = {"data-change", "data-rejected", "stats-change", "stats-rejected", "different-seal"}
    if checks.get("status") != "PASS" or not expected <= checks.keys():
        raise ValueError("missing or failed measured data seal controls")
    data, stats = checks["data-change"], checks["stats-change"]
    family = binding.get("family", "triple")
    for controls in (data, stats):
        for form in ("analytic_literal", "analytic_bind"):
            verify_seal_receipt(controls["positive"][form], True, "selected", family)
    verify_seal_receipt(data["positive_long_reader"], True, "selected", family)
    for field in ("long_reader_revoked", "guard_stopped", "cached_after_commit", "fresh_low_after_commit"):
        verify_seal_receipt(data[field], False, "stats_unconfident", family)
    for field in ("positive_long_reader", "long_reader_revoked", "guard_stopped", "cached_after_commit", "fresh_low_after_commit"):
        if data[field]["result"]["transaction"] != "T" or data[field]["connections"] != 1:
            raise ValueError("measured data seal control lost its reader transaction or session identity")
    operations = {"heap_update": "55P03", "analyze": "55P03", "create_index": "55P03"}
    if (data["locked_operations"] != {**operations, "unrelated_write": "PASS"} or
            data["overlap_after_guard_stop"] != operations or
            data["guard_stopped"]["mod_since_analyze"] != 0 or
            data["cached_after_commit"]["mod_since_analyze"] != 0 or
            data["fresh_low_after_commit"]["mod_since_analyze"] != 1):
        raise ValueError("measured seal lock lifetime or stale-statistics control failed")
    for record in (checks["data-rejected"], checks["stats-rejected"], stats["unarmed"]):
        verify_seal_receipt(record, False, family=family)
    other = read_measured_seal(root / "new-site")
    if other.get("family", "triple") != family or (family == "grouped" and any(
            other[field] != binding[field] for field in ("fixture_sha256", "logical_query_sha256", "catalog_query_sha256",
                                                         "identity_query_sha256", "subject_sha256"))):
        raise ValueError("non-transferability control changed its measured family or proof source")
    physical_fields = ("system_identifier", "timeline", "database", "relation", "tablespace", "filenumber",
                       "heap_bytes", "block_size", "blocks", "relation_path", "heap_sha256")
    if (other["binding_sha256"] == binding["binding_sha256"] or
            other["catalog_sha256"] == binding["catalog_sha256"] or
            any(other[field] != binding[field] for field in physical_fields)):
        raise ValueError("non-transferability control did not independently verify changed statistics on the same heap")
    if ((root / "new-site/windows.h").read_bytes() != (directory / "windows.h").read_bytes() or
            any((root / name).read_text().split()[0] != binding["heap_sha256"] for name in
                ("original-heap.sha256", "stats-heap.sha256")) or
            (root / "data-heap.sha256").read_text().split()[0] == binding["heap_sha256"] or
            ": OK" not in (root / "original-heap-after.txt").read_text()):
        raise ValueError("the measured seal control changed the original heap or fitted windows")
    readiness = {
        "data-before": f"pg_qi measured seal ready: {binding['binding_sha256']}",
        "stats-before": f"pg_qi measured seal ready: {binding['binding_sha256']}",
        "data-restart": "pg_qi measured seal unavailable:",
        "stats-restart": "pg_qi measured seal unavailable: catalogue statistics or definition changed",
        "new-seal": f"pg_qi measured seal ready: {other['binding_sha256']}",
    }
    if any(message not in (root / f"{name}-ready.txt").read_text() for name, message in readiness.items()):
        raise ValueError("missing measured seal control readiness or rejection")
    restart = (root / "data-restart-ready.txt").read_text()
    if not any(f"pg_qi measured seal unavailable: {reason}" in restart for reason in
               ("relation identity or size changed", "heap does not match the frozen data seal")):
        raise ValueError("the changed heap was not independently rejected for a data mismatch")
    different = checks["different-seal"]
    verify_seal_receipt(different, False, "stats_unconfident", family)
    axis = calibration["axes"].index("runtime_identity")
    prior = {window["lower"][axis] for window in calibration["windows"].values()}
    actual = int(different["receipt"]["workload"].split(",")[axis])
    if (different["previous_runtime_identities"] != sorted(prior) or
            different["actual_runtime_identity"] != actual or actual in prior):
        raise ValueError("the non-transferable seal did not demonstrate a different runtime identity")
    verify_reservation_controls(directory, binding, checks, reservation_sources)


def verify_measurement_seal(directory, reservation_sources=None, workload_sources=None, expected_family="triple"):
    missing = [name for name in MEASUREMENT_SEAL_FILES if not (directory / name).is_file()]
    if missing:
        raise ValueError(f"missing measured data seal evidence: {', '.join(missing)}")
    binding = read_measured_seal(directory)
    if binding.get("family", "triple") != expected_family:
        raise ValueError("different measured data seal family")
    if workload_sources is not None:
        verify_workload_sources(directory, expected_family, workload_sources)
        frozen = {name: sha256(directory / name) for name in ("windows.h", "build_ids.h", "calibration.json")}
        actual = {}
        for line in (directory / "confirmation-calibration.sha256").read_text().splitlines():
            checksum, path = line.split("  ", 1)
            name = Path(path).name
            if name in actual:
                raise ValueError("duplicate fitted calibration input")
            actual[name] = checksum
        if actual != frozen:
            raise ValueError("retained calibration differs from the confirmed inputs")
    claimed = binding["binding_sha256"]
    prepared = {}
    for line in (directory / "prepared-seal.sha256").read_text().splitlines():
        expected, name = line.split("  ", 1)
        path = (directory / name).resolve()
        if name in prepared or not path.is_relative_to(directory.resolve()) or sha256(path) != expected:
            raise ValueError(f"measured data seal input differs from its manifest: {name}")
        prepared[name] = expected
    expected_files = {"seal-binding.json", "site-binding.h", "seal-probe.txt",
                      "comparison-heap-proof.sql", "seal-catalog.sql", "seal-identity.sql"}
    if set(prepared) != expected_files:
        raise ValueError("incomplete measured data seal input manifest")
    calibration = json.loads((directory / "calibration.json").read_text())
    if (calibration.get("data_seal_sha256") != claimed or
            calibration.get("family", "triple") != expected_family or
            f'#define SITE_FITTED_SEAL_ID "{claimed}"' not in (directory / "windows.h").read_text().splitlines()):
        raise ValueError("fitted windows differ from the measured data seal")
    for phase in ("training", "validation", "confirmation"):
        samples = json.loads((directory / f"{phase}-samples.json").read_text())
        if not samples or any(sample.get("data_seal") != claimed for sample in samples):
            raise ValueError(f"{phase} samples differ from the measured data seal")
    for name in MEASUREMENT_SEAL_FILES:
        if "/" not in name and name.endswith("-seal-ready.txt"):
            expected = ("pg_qi measured seal unavailable:" if name == "points-seal-ready.txt"
                        else f"pg_qi measured seal ready: {claimed}")
            if expected not in (directory / name).read_text():
                raise ValueError(f"missing actual seal readiness in {name}")
    verify_seal_controls(directory, binding, calibration, reservation_sources)


def verify_grouped_identity(directory, calibration, confirmed):
    from tools.phase7.qib06 import report
    from tools.phase7.select_site.measurement_plan import GROUPED_CONTROL_VALUE, expected_grouped_descriptor

    root = directory / "identity-fitted"
    controls = [json.loads((root / f"{name}.json").read_text())
                for name in ("valid-before", "expired", "valid-after")]
    if json.loads((root / "identity-report.json").read_text()) != {"status": "PASS", "phase": "fitted", "controls": controls}:
        raise ValueError("grouped identity control report differs from actual observations")
    before, expired, after = controls
    result = before["result"]
    seal = calibration["data_seal_sha256"]
    affinity = calibration["cpu_affinity"]
    if (type(result.get("row_count")) is not int or not 1 <= result["row_count"] <= 65537 or
            result.get("sqlstate") != "00000" or result.get("transaction") != "I" or
            result.get("command_tag") != f"SELECT {result['row_count']}" or
            not re.fullmatch(r"[0-9a-f]{64}", result.get("rows_sha256", ""))):
        raise ValueError("invalid grouped identity result")
    for row, name in zip(controls, ("valid-before", "expired", "valid-after"), strict=True):
        if (row["phase"] != name or row["cpu_affinity"] != affinity or row["result"] != result or
                row["descriptor"] != expected_grouped_descriptor() or
                row["data_seal"] != ("unavailable" if name == "expired" else seal)):
            raise ValueError("grouped identity control lost typed parity, affinity or seal identity")
        ready = "pg_qi measured seal unavailable:" if name == "expired" else f"pg_qi measured seal ready: {seal}"
        if ready not in (root / f"{name}-seal-ready.txt").read_text():
            raise ValueError("missing actual grouped identity seal observation")

    def selected(observation):
        receipt = report.receipt_fields(observation["receipt"])
        delegated, invalid = report.check_receipt("qualified", 1, {"kind": "analytic_literal", "analytic_input": GROUPED_CONTROL_VALUE,
                                                                  **result, "types": before["descriptor"]},
                                                  receipt, calibration)
        if not delegated or invalid or observation["provider_scan_notices"] != 1 or receipt.get("provider_scans") != "1":
            raise ValueError("grouped identity control missed actual fitted delegation")

    selected(before["receipt"])
    selected(before["affinity_restored"])
    selected(after["receipt"])
    changed = before["different_affinity"]
    mismatch = report.receipt_fields(before["affinity_refusal"]["receipt"])
    if (not changed or changed == affinity or changed != sorted(set(changed)) or before["restored_affinity"] != affinity or
            before["affinity_refusal"]["provider_scan_notices"] != 0 or mismatch.get("engine") != "postgresql" or
            mismatch.get("provider_scans") != "0" or mismatch.get("proposals") != "0" or
            mismatch.get("reason") != ("site_scope" if len(changed) > 1 else "capacity")):
        raise ValueError("grouped identity affinity change did not refuse natively")
    refusal = expired["receipt"]
    if refusal["provider_scan_notices"] != 0:
        raise ValueError("expired grouped calibration scanned")
    if refusal["receipt"] == "not_observed;reason=uncalibrated;engine=postgresql":
        if not refusal.get("native_plan") or any("Custom Scan" in line or "DuckDB" in line for line in refusal["native_plan"]):
            raise ValueError("expired grouped calibration lacks the native plan observation")
    else:
        fields = report.receipt_fields(refusal["receipt"])
        if (fields.get("engine"), fields.get("reason"), fields.get("provider_scans"), fields.get("proposals")) != (
                "postgresql", "calibration", "0", "0"):
            raise ValueError("expired grouped calibration did not refuse natively")
    fitted = directory / "qi_measured_site.so"
    if sha256(fitted) != confirmed["qi_measured_site.so"]:
        raise ValueError("retained grouped fitted binary differs from confirmation")
    alternate = root / "expired"
    expected_names = {"qi_measured_site.so", "build_ids.h", "windows.h", "site-binding.h"}
    hashes = {}
    for line in (alternate / "build.sha256").read_text().splitlines():
        checksum, name = line.split(None, 1)
        name = Path(name).name
        if name in hashes or name not in expected_names or checksum != sha256(alternate / name):
            raise ValueError("expired grouped module differs from its manifest")
        hashes[name] = checksum
    if (set(hashes) != expected_names or hashes["qi_measured_site.so"] == confirmed["qi_measured_site.so"] or
            (alternate / "windows.h").read_bytes() != (directory / "windows.h").read_bytes() or
            (alternate / "site-binding.h").read_bytes() != (directory / "site-binding.h").read_bytes()):
        raise ValueError("expired grouped control changed the fitted windows or seal")
    expired_ids = re.sub(r"^#define SITE_VALID_FROM .*$", "#define SITE_VALID_FROM INT64CONST(0)",
                         (directory / "build_ids.h").read_text(), flags=re.M)
    expired_ids = re.sub(r"^#define SITE_EXPIRES_AT .*$", "#define SITE_EXPIRES_AT INT64CONST(1)", expired_ids, flags=re.M)
    if expired_ids != (alternate / "build_ids.h").read_text():
        raise ValueError("expired grouped control changed more than the calibration lifetime")
    for name in ("valid-before", "expired", "valid-after"):
        expected = hashes["qi_measured_site.so"] if name == "expired" else confirmed["qi_measured_site.so"]
        if (root / f"{name}-module.sha256").read_text().split()[0] != expected:
            raise ValueError("grouped identity control loaded a different site module")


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
                                           "stats-reference.log", "stats-fixture.log", *CI_FUNCTIONAL_FILES,
                                           "measurement-compilers.log", "prepare-measurement.log", "measurement.log",
                                           "prepare-grouped-measurement.log", "grouped-measurement.log",
                                           "measurement-directory.txt", "grouped-measurement-directory.txt"))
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
    workload_sources = archive_workload_sources(args.archive) if args.archive.is_file() else None
    for family, category, subdir in (("triple", "measurement", "measure"), ("grouped", "measurement-grouped", "measure-grouped")):
        measured_path = qualification / ("measurement-directory.txt" if family == "triple" else "grouped-measurement-directory.txt")
        if not measured_path.is_file():
            continue
        measured = Path(measured_path.read_text().strip()).resolve()
        if not measured.is_relative_to((qualification / subdir).resolve()):
            raise ValueError("measured site is outside the qualification directory")
        files = MEASUREMENT_FILES + MEASUREMENT_SEAL_FILES + SEAL_RESERVATION_FILES + CI_MEASUREMENT_FILES
        if workload_sources is not None:
            files += WORKLOAD_FILES
        if family == "grouped":
            files += GROUPED_SEAL_FILES + GROUPED_IDENTITY_FILES
        retain(measured, category, files)
        # A failed or interrupted phase may have only a completed pair prefix,
        # a partial control report or preparation diagnostics. Preserve those
        # inputs without requiring them in a successful historical archive.
        attempts = {str(path.relative_to(measured)) for pattern in (
            "*.log", "*-native-witness.json", "*-inputs.txt", "*-seal-ready.txt", "seal-check/*.json",
            "seal-check/*.log", "identity-fitted/*.json", "identity-fitted/*.log") for path in measured.glob(pattern)}
        retain(measured, category, (*MEASUREMENT_ATTEMPT_FILES, *sorted(attempts)))
        retain(measured / "qualified-generated", category + "/qualified-generated", CI_DIFFERENTIAL_FILES)
        if states["measurement"] == "PASS" and args.archive.is_file() and archive_needs_measurement_seal(args.archive):
            verify_measurement_seal(measured, archive_reservation_sources(args.archive),
                                    workload_sources[family] if workload_sources is not None else None, family)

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
    requires_seal = archive_needs_measurement_seal(args.archive)
    reservation_sources = archive_reservation_sources(args.archive)
    workload_sources = archive_workload_sources(args.archive)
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
            if requires_seal:
                required.update(f"measurement/{name}" for name in MEASUREMENT_SEAL_FILES)
            if reservation_sources is not None:
                required.update(f"measurement/{name}" for name in SEAL_RESERVATION_FILES)
            if workload_sources is not None:
                required.update(f"measurement/{name}" for name in WORKLOAD_FILES + CI_MEASUREMENT_FILES)
                required.update(f"measurement/qualified-generated/{name}" for name in CI_DIFFERENTIAL_FILES)
                required.update(f"measurement-grouped/{name}" for name in MEASUREMENT_FILES + MEASUREMENT_SEAL_FILES +
                                SEAL_RESERVATION_FILES + CI_MEASUREMENT_FILES + WORKLOAD_FILES + GROUPED_SEAL_FILES + GROUPED_IDENTITY_FILES)
                required.update(f"measurement-grouped/qualified-generated/{name}" for name in CI_DIFFERENTIAL_FILES)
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
        if mode == "none" and requires_seal:
            verify_measurement_seal(index.parent / "measurement", reservation_sources)
        if mode == "none" and workload_sources is not None:
            for family, category in (("triple", "measurement"), ("grouped", "measurement-grouped")):
                verify_ci_site(index.parent, record, category, family, args.revision,
                               reservation_sources, workload_sources[family], True)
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



def require_files(record, required):
    missing = set(required) - record["files"].keys()
    if missing:
        raise ValueError(f"missing current CI evidence: {', '.join(sorted(missing))}")


def verify_ci_site(directory, record, category, family, revision, reservation_sources, workload_sources, differential, source=None):
    from scripts.beta import monitored_evidence as measured
    from tools.phase7 import qualified_differential, qualified_grouped_differential

    files = MEASUREMENT_FILES + MEASUREMENT_SEAL_FILES + SEAL_RESERVATION_FILES + CI_MEASUREMENT_FILES
    if workload_sources is not None:
        files += WORKLOAD_FILES
    if family == "grouped":
        files += GROUPED_SEAL_FILES + GROUPED_IDENTITY_FILES
    require_files(record, (f"{category}/{name}" for name in files))
    site = directory / category
    if (f"pg_qi {revision} (source export)" not in (site / "revisions.txt").read_text().splitlines() or
            "SITE_PGSS_BUILD" in (site / "build_ids.h").read_text()):
        raise ValueError(f"{family}: measurement used a different source or monitoring profile")
    expected_phases = tuple(phase for phase in measured.PHASES if phase != "pgss")
    if family == "grouped":
        expected_phases = (*expected_phases[:-1], "identity", "seal")
    outcomes, interrupted = measured.phase_events(site / "qualification-phases.tsv", expected_phases)
    if interrupted is not None or outcomes != dict.fromkeys(expected_phases, 0):
        raise ValueError(f"{family}: unmonitored measurement phase ledger is incomplete or failed")
    if reservation_sources is None:
        raise ValueError("current CI archive lacks measured seal reservation control source")
    verify_measurement_seal(site, reservation_sources, workload_sources, family)
    calibration_file = site / "calibration.json"
    calibration = measured.read_json(calibration_file)
    seal = calibration["data_seal_sha256"]
    affinity = calibration["cpu_affinity"]
    pair_plan = {"pairs": measured.frozen_pairs(affinity, family), "environment": {"cpu_affinity": affinity}, "family": family}
    result = {"pairs": {phase: measured.sample_pairs(site, phase, pair_plan, seal) for phase in measured.SAMPLE_PHASES}}
    if source is None:
        source = Path(__file__).resolve().parents[2]
    if workload_sources is not None:
        # Replay the same decision code that produced the exact archived inputs.
        for name in ("fit.py", "report.py", "measurement_plan.py", "margin_evidence.py", "seal_binding.py"):
            if sha256(source / WORKLOAD_COMMON[name]) != workload_sources[name]:
                raise ValueError(f"{family}: local evidence replay differs from archived {name}")
        if sha256(source / WORKLOAD_COMMON["grouped_subject.py"]) != workload_sources["grouped_subject.py"]:
            raise ValueError("local grouped descriptor differs from the archived workload")
    for phase in ("fit", "report"):
        if measured.replay_decision(source, site, phase, 0)["status"] != "PASS":
            raise ValueError(f"{family}/{phase}: missing real measured qualification")
    points = measured.verify_points(site, measured.read_json(source / "tools/phase7/select_site/point-reads.json"))
    if not points["passed"]:
        raise ValueError(f"{family}: point-read measurement failed")
    installed = measured.binary_hashes(directory / "build/install.sha256")
    stack = {name: installed[name] for name in ("postgres", "pg_qi.so", "pg_duckdb.so", "libduckdb.so")}
    expected_binaries = set(stack) | {"qi_measured_site.so"}
    phase_binaries = {phase: measured.binary_hashes(site / f"{phase}-binaries.sha256")
                      for phase in measured.SAMPLE_PHASES}
    for phase, binaries in phase_binaries.items():
        if (set(binaries) != expected_binaries or any(not re.fullmatch(r"[a-f0-9]{64}", digest) for digest in binaries.values()) or
                any(binaries[name] != digest for name, digest in stack.items())):
            raise ValueError(f"{family}/{phase}: measurement phases used different or incomplete binary identities")
    confirmed = phase_binaries["confirmation"]
    if family == "grouped":
        verify_grouped_identity(site, calibration, confirmed)
    result.update(data_seal=seal, point_read_samples=points["samples"])
    if not differential:
        return result
    require_files(record, (f"{category}/qualified-generated/{name}" for name in CI_DIFFERENTIAL_FILES))
    qualified = site / "qualified-generated"
    if (status(qualified / "exit.txt", exit_code=True) != "PASS" or
            f"pg_qi measured seal ready: {seal}" not in (qualified / "seal-ready.txt").read_text() or
            measured.binary_hashes(qualified / "binaries.sha256") != confirmed):
        raise ValueError(f"{family}: generated differential did not complete on the fitted binaries and seal")
    document = measured.read_json(qualified / "report.json")
    verifier = qualified_grouped_differential if family == "grouped" else qualified_differential
    coverage = verifier.verify(document, calibration, sha256(calibration_file), revision)
    cases = [json.loads(line) for line in (qualified / "cases.jsonl").read_text().splitlines()]
    if (document["status"] != "PASS" or document["coverage"] != coverage or document["cases"] != cases or
            document["corpus"] != measured.read_json(qualified / "corpus.json")):
        raise ValueError(f"{family}: generated differential summary differs from retained case observations")
    result["coverage"] = coverage
    return result


def check_ci(args):
    """Verify one named check from its own exact workflow's retained artefact."""
    index = args.evidence
    directory = index.parent
    record = json.loads(index.read_text())
    if (record["schema_version"] != SCHEMA_VERSION or record["pg_qi_revision"] != args.revision or
            record["archive"] != archive_identity(args.archive, args.revision) or
            record["origin"] != args.origin or record["run_url"] != args.run_url or record["sanitizer"] != "none" or
            (args.origin != "azure" and not is_workflow_run(args.run_url))):
        raise ValueError("different source, workflow or instrumented CI evidence")
    required = {"build/manifest.txt", "build/build.exit", "build/install.sha256", "build/sources.sha256",
                "qualification/manifest.txt", "qualification/qualification.exit", "qualification/functional.status",
                "qualification/measurement.status", "qualification/sanitizer.status", "qualification/stats-confidence.status",
                "qualification/stats-reference.log", "qualification/stats-fixture.log", "pgss/result.txt",
                *(f"qualification/{name}" for name in CI_FUNCTIONAL_FILES)}
    require_files(record, required)
    for relative, expected in record["files"].items():
        source = (directory / relative).resolve()
        if not source.is_relative_to(directory.resolve()) or sha256(source) != expected:
            raise ValueError(f"CI evidence checksum mismatch: {relative}")
    build, qualification = directory / "build", directory / "qualification"
    states = gate_states(build, qualification)
    manifest = settings(build / "manifest.txt")
    if (states != record["status"] or any(states[key] != "PASS" for key in ("build", "functional", "stats-confidence")) or
            states["sanitizer"] != "NOT_RUN" or (manifest["pg_qi_revision"], manifest["sanitizer"]) != (args.revision, "none") or
            record["pins"] != {key: manifest[key] for key in PINS} or
            not all(re.fullmatch(r"[a-f0-9]{40}", manifest[key]) for key in PINS) or
            (qualification / "manifest.txt").read_bytes() != (build / "manifest.txt").read_bytes() or
            not (directory / "pgss/result.txt").read_text().startswith("PGSS fixture PASS ")):
        raise ValueError("functional qualification failed or its source and evidence differ")
    result = {"gate": args.gate, "status": "PASS", "revision": args.revision, "origin": args.origin}
    workload_sources = archive_workload_sources(args.archive)
    if workload_sources is not None and "PASS grouped COUNT/SUM:" not in (qualification / "qualified.log").read_text():
        raise ValueError("missing functional grouped execution proof")
    if args.gate == "functional":
        return result
    if states["qualification"] != "PASS" or states["measurement"] != "PASS":
        raise ValueError(f"real measurement required; qualification={states['qualification']}, measurement={states['measurement']}")
    require_files(record, {"qualification/result.txt"})
    if (qualification / "result.txt").read_text().strip() != f"Qualified beta PASS {args.revision}":
        raise ValueError("qualification result differs from CI revision")
    reservation_sources = archive_reservation_sources(args.archive)
    differential = args.gate == "differential"
    if workload_sources is None:
        with historical_replay_source(args.archive, args.revision, Path(__file__).resolve().parents[2]) as source:
            result.update(verify_ci_site(directory, record, "measurement", "triple", args.revision, reservation_sources,
                                         None, differential, source))
    else:
        result.update(verify_ci_site(directory, record, "measurement", "triple", args.revision, reservation_sources,
                                     workload_sources["triple"], differential))
        result["grouped"] = verify_ci_site(directory, record, "measurement-grouped", "grouped", args.revision,
                                           reservation_sources, workload_sources["grouped"], differential)
    return result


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
    ci_args = commands.add_parser("check-ci")
    ci_args.add_argument("--gate", choices=CI_GATES, required=True)
    ci_args.add_argument("--origin", choices=ORIGINS, required=True)
    ci_args.add_argument("--run-url")
    ci_args.add_argument("evidence", type=Path)
    for command in (collect_args, check_args, ci_args):
        command.add_argument("--archive", type=Path, required=True)
        command.add_argument("--revision", required=True)
    args = parser.parse_args()
    try:
        result = {"collect": collect, "check-release": check_release, "check-ci": check_ci}[args.command](args)
    except (OSError, EOFError, ValueError, tarfile.TarError, KeyError) as error:
        print(json.dumps({"schema_version": SCHEMA_VERSION, "pg_qi_revision": args.revision,
                          "technical_status": "FAIL", "reason": str(error)}))
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
