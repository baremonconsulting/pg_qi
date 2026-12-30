"""Verify one complete PQ-102 monitored measurement attempt from retained evidence."""

import csv
import gzip
import itertools
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from statistics import median, quantiles

from scripts.beta.evidence import (MEASUREMENT_FILES, MEASUREMENT_SEAL_FILES, archive_reservation_sources,
                                   archive_workload_sources, read_measured_seal, sha256, verify_measurement_seal)
from tools.phase7.select_site.margin_evidence import stage_times
from tools.phase7.select_site.measurement_plan import (grouped_cohort, grouped_descriptor, instance_confirmation_plan,
                                                      instance_plan, parse_affinity, phase_inputs, sample_family)


PROFILES = ("top-off", "top-on", "all-off", "all-on")
PHASES = ("lifecycle", "training", "validation", "fit", "confirmation", "report", "instances",
          "replacement", "gates", "points", "pgss", "seal")
SAMPLE_PHASES = ("training", "validation", "confirmation")
LOADED_POINT_COMPARISON = {"scope": "incremental_loaded_stack", "baseline_lane": "loaded_off"}
POINT_KINDS = ("obj_get", "assoc_range", "assoc_count")
POINT_FORMS = ("simple", "bind")
OUTCOMES = ("PASS", "PERFORMANCE_FAIL", "GATE_FAIL", "UNQUALIFIED_ERROR", "INFRA_INVALID", "NOT_RUN")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_json(path):
    return json.loads(path.read_text())


def frozen_pairs(affinity, family="triple"):
    """The actual planned input and lane sequence, fixed before timing starts."""
    affinity = parse_affinity(affinity)
    phases = {
        "training": instance_plan(phase_inputs(family, "training"), 4, random.Random(16497913), affinity),
        "validation": instance_plan(phase_inputs(family, "validation"), 6, random.Random(82401151), affinity),
        "confirmation": instance_confirmation_plan(affinity, family),
    }
    return {phase: [{"block": block, "instance": instance, "form": form, "sessions": sessions,
                     "input": value, "lanes": list(lanes),
                     **({"cohort": grouped_cohort(value)} if family == "grouped" else {})}
                    for block, (instance, form, sessions, value, lanes) in enumerate(pairs)]
            for phase, pairs in phases.items()}


def phase_events(path, phases=PHASES):
    """A complete terminal prefix of the declared phase sequence, or one interrupted phase."""
    with path.open(newline="") as stream:
        reader = csv.DictReader(stream, delimiter="\t")
        require(reader.fieldnames == ["phase", "event", "utc", "exit"], "invalid phase ledger header")
        rows = list(reader)
    outcomes = {}
    interrupted = None
    while rows:
        require(len(outcomes) < len(phases), "unexpected extra phase")
        phase = phases[len(outcomes)]
        start = rows.pop(0)
        require(start["phase"] == phase and start["event"] == "start" and start["exit"] == "" and
                bool(start["utc"]), f"unplanned or duplicate phase {start!r}")
        if not rows:
            interrupted = phase
            break
        end = rows.pop(0)
        require(end["phase"] == phase and end["event"] == "end" and end["exit"].isdigit() and
                bool(end["utc"]), f"missing terminal phase receipt for {phase}")
        code = int(end["exit"])
        require(0 <= code <= 255, f"invalid exit code for {phase}")
        outcomes[phase] = code
        if code:
            require(not rows, "phase executed after a terminal failure")
    return outcomes, interrupted


def sample_pairs(site, phase, plan, seal):
    rows = read_json(site / f"{phase}-samples.json")
    with (site / f"{phase}-progress.jsonl").open() as progress:
        pairs = [json.loads(line) for line in progress]
    expected = plan["pairs"][phase]
    require(len(pairs) == len(expected) and rows == [row for pair in pairs for row in pair],
            f"{phase}: incomplete or inconsistent recorded samples")
    family = plan.get("family", "triple")
    require(sample_family(rows) == family, f"{phase}: measured SQL family differs")
    if family == "grouped":
        grouped_descriptor(rows)
    for pair, block in zip(pairs, expected, strict=True):
        require(len(pair) == 2 and [row["lane"] for row in pair] == block["lanes"],
                f"{phase}: lane order differs in block {block['block']}")
        for row in pair:
            require(all(row[key] == block[key] for key in ("block", "instance", "form", "sessions", "input")),
                    f"{phase}: sample differs from frozen block {block['block']}")
            require(row.get("cohort") == block.get("cohort"), f"{phase}: sample differs from its frozen cohort")
            require(row["cpu_affinity"] == plan["environment"]["cpu_affinity"] and row["data_seal"] == seal,
                    f"{phase}: CPU affinity or data seal differs")
            require(0 < row["first_row_ms"] <= row["completion_ms"] and math.isfinite(row["completion_ms"]),
                    f"{phase}: invalid timing")
            stage_times(row)
        native, adopt = sorted(pair, key=lambda row: row["lane"] != "native")
        require(native["result"] == adopt["result"], f"{phase}: native/adopt result differs")
        receipt = dict(item.split("=", 1) for item in adopt["witness"].split(";"))
        require(all(receipt.get(key) == value for key, value in
                    {"engine": "duckdb", "eligible": "pass", "safe": "pass", "beneficial": "pass",
                     "provider_scans": "1"}.items()), f"{phase}: a planned pair missed its witnessed delegation")
        require(int(receipt["workload"].split(",")[9]) == block["sessions"], f"{phase}: wrong session load")
    require(f"pg_qi measured seal ready: {seal}" in (site / f"{phase}-seal-ready.txt").read_text(),
            f"{phase}: missing live seal readiness")
    return len(pairs)


def binary_hashes(path):
    result = {}
    for line in path.read_text().splitlines():
        digest, name = line.split(None, 1)
        name = Path(name).name
        require(name not in result, f"duplicate binary {name} in {path.name}")
        result[name] = digest
    return result


def verify_phase_binaries(site, phase, plan):
    observed = binary_hashes(site / f"{phase}-binaries.sha256")
    stack = ("postgres", "pg_qi.so", "pg_duckdb.so", "libduckdb.so", "pg_stat_statements.so")
    require(set(observed) == set(stack) | {"qi_measured_site.so"} and
            all(re.fullmatch(r"[a-f0-9]{64}", digest) for digest in observed.values()),
            f"{phase}: incomplete or invalid measured binary identities")
    for key in stack:
        require(observed[key] == plan["installed_binaries"][key], f"{phase}: different installed {key}")
    if phase == "confirmation":
        require(observed["qi_measured_site.so"] == sha256(site / "qi_measured_site.so"),
                "the retained fitted site module differs from the measured module")


def replay_decision(source, site, phase, recorded_exit):
    """Re-evaluate the exact raw input offline, never take another time sample."""
    tool = "fit.py" if phase == "fit" else "report.py"
    outcome_name = "fit-outcome.json" if phase == "fit" else "confirmation-outcome.json"
    outcome = read_json(site / outcome_name)
    files = ["seal-binding.json"]
    if phase == "fit":
        files += ["training-samples.json", "validation-samples.json", "fixture-windows.h"]
        outputs = ("calibration.json", "windows.h")
    else:
        files += ["calibration.json", "confirmation-samples.json"]
        outputs = ("confirmation-report.json",)
    with tempfile.TemporaryDirectory(prefix="pgqi-replay-") as temp:
        scratch = Path(temp)
        for name in files:
            shutil.copyfile(site / name, scratch / name)
        result = subprocess.run([sys.executable, str(source / "tools/phase7/select_site" / tool), str(scratch)],
                                text=True, capture_output=True,
                                env={**os.environ, "PYTHONOPTIMIZE": "0", "PYTHONDONTWRITEBYTECODE": "1",
                                     "PYTHONPATH": str(source)})
        require(result.returncode == recorded_exit, f"{phase}: offline replay exit differs")
        require(read_json(scratch / outcome_name) == outcome, f"{phase}: offline outcome differs")
        if recorded_exit == 0:
            require(all((scratch / name).read_bytes() == (site / name).read_bytes() for name in outputs),
                    f"{phase}: regenerated output differs")
        elif phase == "fit":
            require(not (site / "calibration.json").exists(), "an unsuccessful fit retained installed calibration")
        else:
            require(not (site / "confirmation-report.json").exists(), "a failed confirmation retained a PASS report")
    return outcome


def stats(values):
    return {"median_us": median(values), "p99_us": quantiles(values, n=100)[98], "reads": len(values)}


def overhead(blocks, lanes, lane, baseline):
    delta = median(block[lane] - block[baseline] for block in blocks)
    reference = median(block[baseline] for block in blocks)
    pooled_delta = lanes[lane]["median_us"] - lanes[baseline]["median_us"]
    return {"median_us": delta, "median_ratio": delta / reference,
            "p99_us": lanes[lane]["p99_us"] - lanes[baseline]["p99_us"],
            "pooled_median_us": pooled_delta, "pooled_median_ratio": pooled_delta / lanes[baseline]["median_us"]}


def same_numbers(actual, expected):
    if isinstance(expected, dict):
        return isinstance(actual, dict) and set(actual) == set(expected) and all(
            same_numbers(actual[key], value) for key, value in expected.items())
    if isinstance(expected, list):
        return isinstance(actual, list) and len(actual) == len(expected) and all(
            same_numbers(a, b) for a, b in zip(actual, expected, strict=True))
    if type(expected) is float:
        return isinstance(actual, (int, float)) and math.isclose(actual, expected, rel_tol=1e-12, abs_tol=1e-9)
    return actual == expected


def point_read_layout(spec, report):
    """Keep the old native label for the historical loaded-stack evidence."""
    comparison = spec.get("comparison")
    if comparison is None:
        require("comparison" not in report, "unexpected comparison in legacy point-read evidence")
        baseline = "native"
    else:
        require(comparison == LOADED_POINT_COMPARISON and report.get("comparison") == comparison,
                "point-read comparison scope or baseline differs")
        baseline = comparison["baseline_lane"]
    lanes = (baseline, "observing", "routed")
    comparisons = {"overhead": ("routed", baseline), "overhead_over_observing": ("routed", "observing"),
                   f"observing_over_{baseline}": ("observing", baseline)}
    return lanes, comparisons


def point_delegations(decisions, expected_reads):
    require(all(type(count) is int and count > 0 and
                re.fullmatch(r"engine=(?:postgresql|duckdb);reason=[a-z][a-z0-9_]*;proposals=(?:None|[0-9]+)", key)
                for key, count in decisions.items()) and sum(decisions.values()) == expected_reads,
            "incomplete or unattributed point-read decisions")
    return sum(count for key, count in decisions.items() if key.startswith("engine=duckdb;"))


def verify_points(site, spec):
    """Recompute the original paired-block and tail metrics from every raw point read."""
    report = read_json(site / "point-reads-report.json")
    require(report["spec_sha256"] == sha256(site / "point-reads.json") and
            read_json(site / "point-reads.json") == spec, "different frozen point-read method")
    limits, method = spec["limits"], spec["method"]
    require(report["limits"] == limits and report["runs"] == method["runs"], "different point-read limits or run count")
    rng = random.Random(20261130)
    violations = []
    delegated = 0
    samples = 0
    require(set(report["results"]) == {f"{kind}/{form}" for kind in POINT_KINDS for form in POINT_FORMS},
            "missing or extra point-read cells")
    lanes_in_order, comparisons = point_read_layout(spec, report)
    orders = list(itertools.permutations(lanes_in_order))
    with gzip.open(site / "point-read-samples.csv.gz", "rt", newline="") as stream:
        reader = csv.DictReader(stream)
        require(reader.fieldnames == ["run", "cell", "block", "position", "lane", "read", "key", "latency_us"],
                "invalid point-read sample format")
        for kind in POINT_KINDS:
            for form in POINT_FORMS:
                cell = f"{kind}/{form}"
                runs = []
                for run in range(method["runs"]):
                    latency = {lane: [] for lane in lanes_in_order}
                    blocks = []
                    for block in range(method["blocks"]):
                        keys = [(str(rng.randint(1, 1000000)) if kind == "obj_get" else
                                 f"{rng.randint(1, 250000)}:{rng.randint(1, 4)}")
                                for _ in range(method["reads_per_block"])]
                        block_medians = {}
                        for position, lane in enumerate(orders[block % len(orders)]):
                            values = []
                            for index, key in enumerate(keys):
                                row = next(reader, None)
                                require(row is not None, f"incomplete point reads in {cell}")
                                expect = {"run": str(run), "cell": cell, "block": str(block), "position": str(position),
                                          "lane": lane, "read": str(index), "key": key}
                                require(all(row[name] == value for name, value in expect.items()),
                                        f"point-read sample differs from the frozen order in {cell}")
                                elapsed = float(row["latency_us"])
                                require(math.isfinite(elapsed) and elapsed > 0, "invalid point-read latency")
                                values.append(elapsed)
                                samples += 1
                            latency[lane].extend(values)
                            block_medians[lane] = median(values)
                        blocks.append(block_medians)
                    lanes = {lane: stats(values) for lane, values in latency.items()}
                    record = {"lanes": lanes, "block_medians_us": blocks}
                    record.update({name: overhead(blocks, lanes, *pair) for name, pair in comparisons.items()})
                    runs.append(record)
                aggregate = {name: {metric: median(run[name][metric] for run in runs)
                                    for metric in runs[0][name]} for name in comparisons}
                actual = report["results"][cell]
                require(same_numbers(actual["runs"], runs) and same_numbers(actual["median_of_runs"], aggregate),
                        f"point-read arithmetic differs in {cell}")
                decisions = actual["decisions"]
                cell_delegated = point_delegations(decisions, method["runs"] * method["blocks"] * method["reads_per_block"])
                require(cell_delegated == actual["delegated_reads"], "point-read delegation count differs")
                delegated += cell_delegated
                measured = aggregate["overhead"]
                for limit, value in (("median_overhead_us", measured["median_us"]),
                                     ("median_overhead_ratio", measured["median_ratio"]),
                                     ("p99_overhead_us", measured["p99_us"]), ("delegated_reads", cell_delegated)):
                    if value > limits[limit]:
                        violations.append(f"{cell} {limit}={value:.3f} > {limits[limit]}")
        require(next(reader, None) is None, "unplanned extra point-read samples")
    require(report["violations"] == violations and report["passed"] is (not violations),
            "point-read gate result differs from the raw evidence")
    return {"samples": samples, "delegated_reads": delegated, "violations": violations, "passed": not violations}


def inspect_attempt(source, attempt, plan, profile, prepare_exit, run_exit, relative_site):
    """Return a reproducible status without inferring a timing PASS from partial work."""
    result = {"profile": profile, "prepare_exit": prepare_exit, "run_exit": run_exit,
              "site": relative_site, "phases": {}, "pairs": {}, "seal_controls": "NOT_RUN"}
    if prepare_exit != 0:
        result.update(status="UNQUALIFIED_ERROR", reason="preparation failed; no automatic infrastructure classification")
        return result
    require(relative_site is not None, "successful preparation has no identified site")
    site = (attempt / relative_site).resolve()
    require(site.is_relative_to(attempt.resolve()) and site.is_dir(), "measurement site is outside its attempt")
    seal = read_measured_seal(site)["binding_sha256"]
    result["seal"] = seal
    track, planning = profile.split("-")
    require(f"#define SITE_MONITOR_PROFILE QI_MONITOR_PGSS_{track.upper()}_{planning.upper()}" in
            (site / "build_ids.h").read_text().splitlines(), "actual monitoring profile differs from plan")
    require(f"pg_qi {plan['revision']} (source export)" in (site / "revisions.txt").read_text().splitlines(),
            "prepared site uses a different source revision")
    ledger = site / "qualification-phases.tsv"
    if not ledger.is_file():
        result.update(status="UNQUALIFIED_ERROR", reason="attempt did not start its phase ledger")
        return result
    phases, interrupted = phase_events(ledger)
    result["phases"] = {phase: phases.get(phase) for phase in PHASES}
    for phase in SAMPLE_PHASES:
        if phases.get(phase) == 0:
            result["pairs"][phase] = sample_pairs(site, phase, plan, seal)
            verify_phase_binaries(site, phase, plan)
    if interrupted:
        result.update(status="UNQUALIFIED_ERROR", reason=f"phase {interrupted} has no terminal receipt")
        return result
    failed = next((name for name, code in phases.items() if code != 0), None)
    if failed:
        require(run_exit == phases[failed], "attempt exit differs from the recorded failed phase")
    elif run_exit != 0 or len(phases) != len(PHASES):
        result.update(status="UNQUALIFIED_ERROR", reason="attempt has incomplete terminal phase receipts")
        return result

    for name in ("fit", "report"):
        if name not in phases:
            continue
        outcome_file = site / ("fit-outcome.json" if name == "fit" else "confirmation-outcome.json")
        if outcome_file.is_file():
            outcome = replay_decision(source, site, name, phases[name])
            result[name] = outcome
            if name == "report" and phases[name] == 0:
                groups = read_json(site / "confirmation-report.json")
                result["confirmed_groups"] = len(groups)
                result["confirmation_hits"] = sum(group["confirmed_interval_hits"] for group in groups.values())
                result["max_upper_ratio"] = max(group["upper_95pct_median_paired_ratio"] for group in groups.values())
            elif name == "report" and outcome["status"] == "PERFORMANCE_FAIL":
                groups = outcome["groups"]
                result["confirmed_groups"] = len(groups)
                result["confirmation_hits"] = sum(group["confirmed_interval_hits"] for group in groups.values())
                result["max_upper_ratio"] = max(group["upper_95pct_median_paired_ratio"] for group in groups.values())
        elif phases[name] == 0:
            raise ValueError(f"missing successful {name} outcome")
    if "points" in phases and (site / "point-reads-report.json").is_file():
        result["points"] = verify_points(site, plan["point_spec"])
        require(phases["points"] == (0 if result["points"]["passed"] else 1), "point-read exit differs from its limits")

    if failed:
        result.update(status="UNQUALIFIED_ERROR", reason=f"phase {failed} exited {phases[failed]}; cause unclassified",
                      failed_phase=failed)
        if failed in ("fit", "report") and result.get(failed, {}).get("status") == "PERFORMANCE_FAIL":
            result.update(status="PERFORMANCE_FAIL", reason=f"{failed}: predeclared timing threshold violated")
        elif failed == "report" and result.get("report", {}).get("status") == "GATE_FAIL":
            result.update(status="GATE_FAIL", reason=result["report"]["reason"])
        elif failed == "points" and "points" in result and result["points"]["delegated_reads"] == 0:
            result.update(status="PERFORMANCE_FAIL", reason="points: predeclared latency threshold violated")
        elif failed == "points" and "points" in result:
            result.update(status="GATE_FAIL", reason="points: unexpected delegation")
        elif failed in ("fit", "report") and failed not in result:
            result.update(status="UNQUALIFIED_ERROR", reason=f"{failed}: no complete outcome to classify")
        return result

    required = MEASUREMENT_FILES + MEASUREMENT_SEAL_FILES + ("pgss-report.json", "pgss-controls.json", "pgss-seal-ready.txt")
    require(all((site / name).is_file() for name in required), "a successful attempt lacks required raw evidence")
    archive = attempt.parent.parent / "inputs/source.tar.gz"
    workloads = archive_workload_sources(archive)
    verify_measurement_seal(site, archive_reservation_sources(archive),
                            workloads["triple"] if workloads is not None else None)
    require(f"pg_qi measured seal ready: {seal}" in (site / "pgss-seal-ready.txt").read_text(),
            "PGSS controls did not verify the same live seal")
    pgss = read_json(site / "pgss-report.json")
    controls = read_json(site / "pgss-controls.json")
    require(bool(pgss) and controls.get("cancel_provider", {}).get("actual_scan_seen") is True,
            "missing witnessed PGSS control")
    require(result.get("fit", {}).get("status") == "PASS" and result.get("report", {}).get("status") == "PASS" and
            result.get("points", {}).get("passed") is True, "missing actual successful measured gate")
    result.update(status="PASS", reason="all phases completed within the frozen limits", seal_controls="PASS")
    return result
