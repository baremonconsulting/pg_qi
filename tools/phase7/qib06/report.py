#!/usr/bin/env python3
"""Reconcile the approved pilot matrix and report its observed gates."""

import argparse
import collections
import json
import math
import tarfile
from pathlib import Path
from statistics import median

from ..select_site.measurement_plan import (PROFILE_SCHEMA, calibration_configuration, calibration_work_mem, group_name,
                                            work_mem_setting)
from . import contract
from .contract import ANALYTIC, MODES


# The pilot's short-read latency limits: name, percentile, relative limit (percent) and absolute limit (ns).
OVERHEAD_LIMITS = (("p95", .95, 15, 25000), ("p99", .99, 20, 50000))
OBSERVED_RECEIPT_FIELDS = {"sequence", "engine", "eligible", "safe", "beneficial", "provider_scans",
                           "reason", "delivery", "proposals", "invocation", "protocol", "provider",
                           "plan", "profile"}
COMPLETION_REFUSALS = ("resource_completion", "source_data", "time_completion")


def percentile(rows, metric, fraction):
    values = sorted(row[metric] for row in rows if row[metric] is not None)
    if not values:
        return None
    return values[math.ceil(fraction * len(values)) - 1]


def status(condition, complete=True):
    return ("PASS" if condition else "FAIL") if complete else "NOT_RUN"


def within_overhead(reference, actual, percent, absolute):
    delta = actual - reference
    return delta <= absolute and 100 * delta <= percent * reference


def pair_bound(ratios):
    if len(ratios) != contract.BLOCKS_PER_CELL:
        return None
    # Tenth order statistic of 12 independent paired block ratios.
    return sorted(ratios)[9]


def receipt_fields(raw):
    fields = {}
    for token in raw.split(";"):
        if "=" not in token:
            continue
        key, value = token.split("=", 1)
        if key in fields:
            raise ValueError(f"duplicate execution receipt field: {key}")
        fields[key] = value
    return fields


def check_receipt_sequence(row, fields, sequences, location):
    if "sequence" in fields:
        sequence = int(fields["sequence"])
        if sequence <= sequences.get(row["worker"], 0):
            raise ValueError(f"stale execution receipt in {location}")
        sequences[row["worker"]] = sequence


def valid_receipt_shape(mode, request, evidence):
    """Prove the actual V1 receipt shape for the frozen routing modes."""
    raw = request.get("receipt", "")
    if mode == "postgresql":
        return raw == ""
    if mode in ("off", "shadow"):
        return raw == "none"
    if mode != "qualified":
        return False
    if raw.startswith("not_observed;"):
        return (set(evidence) == {"engine", "reason"} and len(raw.split(";")) == 3
                and evidence["engine"] == "postgresql"
                and evidence["reason"] in ("explain", "executor", "side_effects", "downstream",
                                           "uncalibrated", "capture", "provider"))
    if not raw.startswith("sequence=") or any("=" not in token for token in raw.split(";")):
        return False
    if set(evidence) not in (OBSERVED_RECEIPT_FIELDS, OBSERVED_RECEIPT_FIELDS | {"workload"}):
        return False
    numbers = [evidence[name] for name in ("sequence", "provider_scans", "proposals", "plan")]
    if not all(value.isascii() and value.isdecimal() for value in numbers):
        return False
    try:
        sequence, scans, proposals, plan = map(int, numbers)
    except ValueError:
        return False
    if (numbers != list(map(str, (sequence, scans, proposals, plan)))
            or not 0 < sequence < 2**64 or not 0 <= plan < 2**64 or scans >= 2**32 or proposals >= 2**32
            or (scans > 0 and plan == 0)
            or not evidence["reason"] or not evidence["profile"] or not evidence["provider"]
            or evidence["eligible"] not in ("pass", "unknown") or evidence["safe"] not in ("pass", "unknown")
            or evidence["beneficial"] not in ("pass", "veto", "unknown", "not_evaluated")
            or evidence["invocation"] not in ("simple", "custom_bind", "generic_bind", "cursor", "sql_execute",
                                              "spi", "other") or evidence["protocol"] not in ("text", "binary", "mixed")):
        return False
    if evidence.get("engine") == "duckdb":
        return proposals > 0 and scans > 0 and evidence.get("delivery") == "materialized"
    if evidence["engine"] != "postgresql" or evidence["delivery"] != "native" or evidence["reason"] == "selected":
        return False
    if scans == 0:
        return True
    # Only an approved private analytic materialisation may have scanned
    # before a native completion retry. A pre-admission refusal has no scans.
    return (request["kind"] in ANALYTIC and proposals > 0 and evidence.get("provider") == "pg_duckdb"
            and evidence["reason"] in COMPLETION_REFUSALS
            and all(evidence.get(gate) == "pass" for gate in ("eligible", "safe", "beneficial")))


def check_receipt(mode, clients, request, selected, calibration, *, strict=False):
    delegated = selected.get("engine") == "duckdb"
    if strict and not valid_receipt_shape(mode, request, selected):
        return delegated, True
    scanned = strict and int(selected.get("provider_scans", "0")) > 0
    if not delegated and not scanned:
        return False, selected.get("engine") not in (None, "postgresql")
    if mode != "qualified" or request["kind"] not in ANALYTIC:
        return delegated, True
    form = request["kind"].split("_", 1)[1]
    try:
        profile_id = selected["profile"]
        schema = calibration.get("schema")
        if schema == PROFILE_SCHEMA:
            profile = calibration["windows"][profile_id]
            if profile["form"] != form:
                return delegated, True
            expected_profile = (f"{group_name(form, profile['instance'], profile['sessions'])}-"
                                f"{calibration['sample_sha256'][:16]}")
        elif schema is None:
            profile = calibration["profiles"][form]
            expected_profile = f"{form}-{calibration['sample_sha256'][:16]}"
        else:
            return delegated, True
        axes = selected["workload"].split(",")
        if strict and not all(value.isascii() and value.isdecimal() for value in axes):
            return delegated, True
        workload = list(map(int, axes))
        scans = int(selected["provider_scans"])
        sequence = int(selected["sequence"])
        concurrent = workload[calibration["axes"].index("concurrent_queries")]
    except (IndexError, KeyError, ValueError):
        return delegated, True
    proved = (
        profile_id == expected_profile
        and selected.get("provider") == "pg_duckdb"
        and all(selected.get(field) == "pass" for field in ("eligible", "safe", "beneficial"))
        and (selected.get("reason") == "selected" if delegated else selected.get("reason") in COMPLETION_REFUSALS)
        and scans >= 1 and sequence > 0 and concurrent == clients
        and len(workload) == len(profile["lower"]) == len(profile["upper"])
        and all(low <= measured <= high for low, measured, high in zip(profile["lower"], workload, profile["upper"]))
    )
    return delegated, not proved


def focused(corpus, visits, cells, identity=None, calibration=None):
    """PQ-89: the pilot's short-read overhead rule on a focused run of the chosen cells.

    Every visit must be one the confirmation plans for these cells, in its frozen order and cache cohort. Each cell
    keeps the confirmation report's p95 and p99 rule against the same cell's native visits. Each block also pairs its
    own visits: the median short read of a mode minus the native median, with a one-sided sign test over the blocks.
    The run is valid only without read errors, without a result that differs from the block's native visit and
    without a DuckDB execution other than a qualified analytic read; an invalid run's latencies are no evidence.
    """
    observed = contract.validate_visits(corpus, visits, identity, cells=cells)
    short_rows = collections.defaultdict(list)
    block_medians = {}
    errors = collections.Counter()
    parity_failures = unexpected_delegations = 0
    fields = ("row_count", "rows_sha256", "types", "sqlstate", "transaction")
    for (clients, cache, index, mode), visit in observed.items():
        native = observed.get((clients, cache, index, "postgresql"))
        if native is not None and mode != "postgresql":
            for row, reference in zip(visit["requests"], native["requests"], strict=True):
                parity_failures += any(row.get(field) != reference.get(field) for field in fields)
        sequences = {}
        for row in visit["requests"]:
            # As in the confirmation: DuckDB may run only qualified analytic reads, and no other engine may appear.
            evidence = receipt_fields(row.get("receipt", ""))
            if calibration is not None:
                check_receipt_sequence(row, evidence, sequences, f"{clients}/{cache}/{index}/{mode}/{row['index']}")
                _, invalid = check_receipt(mode, clients, row, evidence, calibration, strict=True)
                unexpected_delegations += invalid
            else:
                engine = evidence.get("engine")
                unexpected_delegations += (engine not in (None, "postgresql", "duckdb") or engine == "duckdb"
                                           and (mode != "qualified" or row["kind"] not in ANALYTIC))
        residency = visit["cache_prepared_ppm"]
        if not (residency >= 900000 if cache == "warm" else 500000 <= residency < 900000):
            raise ValueError(f"wrong cache cohort in {clients}/{cache}/{index}/{mode}")
        for row in visit["requests"]:
            if row["completion_ns"] != row["end_ns"] - row["start_ns"] or row["completion_ns"] <= 0:
                raise ValueError(f"invalid request timestamps in {clients}/{cache}/{index}/{mode}")
            if row["sqlstate"] != "00000":
                errors[f"{clients}/{cache}/{mode}/{row['sqlstate']}"] += 1
        short = [row for row in visit["requests"] if row["kind"] not in ANALYTIC]
        short_rows[clients, cache, mode].extend(short)
        block_medians[clients, cache, index, mode] = median(row["completion_ns"] for row in short)
    cells_report, paired = {}, {}
    for (clients, cache, mode), short in sorted(short_rows.items()):
        name = f"{clients}/{cache}/{mode}"
        cell = {"requests": len(short), "short_p95_ns": percentile(short, "completion_ns", .95),
                "short_p99_ns": percentile(short, "completion_ns", .99)}
        if mode != "postgresql":
            native = short_rows[clients, cache, "postgresql"]
            for limit, fraction, percent, absolute in OVERHEAD_LIMITS:
                actual = percentile(short, "completion_ns", fraction)
                reference = percentile(native, "completion_ns", fraction)
                cell[limit + "_overhead"] = {
                    "reference_ns": reference, "delta_ns": actual - reference,
                    "relative_pct": 100 * (actual - reference) / reference,
                    "status": status(within_overhead(reference, actual, percent, absolute)),
                }
            deltas = [block_medians[clients, cache, index, mode] - block_medians[clients, cache, index, "postgresql"]
                      for index in range(contract.BLOCKS_PER_CELL)
                      if (clients, cache, index, mode) in block_medians
                      and (clients, cache, index, "postgresql") in block_medians]
            slower = sum(delta > 0 for delta in deltas)
            paired[name] = {
                "blocks": len(deltas), "slower_blocks": slower,
                "median_block_delta_ns": median(deltas) if deltas else None,
                "sign_test_p": sum(math.comb(len(deltas), k) for k in range(slower, len(deltas) + 1)) / 2 ** len(deltas),
            }
        cells_report[name] = cell
    return {"valid": not errors and not parity_failures and not unexpected_delegations,
            "cells": cells_report, "paired": paired, "errors": dict(errors),
            "parity_failures": parity_failures, "unexpected_delegations": unexpected_delegations}


def cancellation_status(controls):
    jobs = controls.get("cancellations", [])
    if any(job["status"] not in ("PASS", "FAIL", "NOT_RUN") for job in jobs):
        raise ValueError("invalid cancellation control status")
    if any(job["status"] == "FAIL" for job in jobs):
        return "FAIL"
    if len(jobs) != 12 or any(job["status"] == "NOT_RUN" for job in jobs):
        return "NOT_RUN"
    times = sorted(job["elapsed_ms"] for job in jobs)
    return status(all(job["delegated_scan"] is True and job["sent"] is True and job["session_recovered"] is True
                      and job["sqlstate"] == "57014" for job in jobs)
                  and all(math.isfinite(value) for value in times)
                  and 0 <= times[0] and times[-1] <= 1000 and times[math.ceil(.95 * len(times)) - 1] <= 250)


def one_scan(receipt):
    return receipt.get("engine") == "duckdb" and receipt.get("provider_scans") == "1"


def stop_verdict(observation, expected_seal=None):
    """The STOP control's one rule, which the collector records and the report applies again. Within 60 s the same
    stack is restored, a native read follows, and the restored qualified read shows one DuckDB scan; otherwise FAIL.
    The control proves STOP only when the portal was accepted with one DuckDB scan, awaited its Bind and was closed;
    a restore without that proof is NOT_RUN."""
    restored = (0 <= observation["elapsed_seconds"] <= 60 and observation["stack_identity_matches"] is True
                and observation["native_restore"].get("engine") == "postgresql" and one_scan(observation["restored"]))
    if expected_seal is not None:
        seals = observation.get("data_seal", {})
        restored = restored and all(seals.get(stage) == expected_seal for stage in ("initial", "stopped", "restored"))
    if not restored:
        return "FAIL"
    proved = (one_scan(observation["portal_receipt"]) and observation["awaiting_bind"] is True
              and observation["portal_closed"] is True)
    return "PASS" if proved else "NOT_RUN"


def stop_status(controls, expected_seal=None):
    observation = controls.get("stop", {})
    outcome = observation.get("status", "NOT_RUN")
    if outcome in ("FAIL", "NOT_RUN"):
        return outcome
    if outcome != "PASS":
        raise ValueError("invalid STOP control status")
    return stop_verdict(observation, expected_seal)


def summarize(corpus, observed, calibration, controls, identity=None, *, strict_receipts=False):
    visits = contract.validate_visits(corpus, observed, identity)

    effects = collections.defaultdict(list)
    errors = collections.Counter()
    refusals = collections.Counter()
    engagements = collections.Counter()
    false_accepts = parity_failures = delegates = warm_controls = missing_receipts = 0
    postgres_with_scans = 0
    memory_peak = max_rss = max_wchar = 0
    largest_spill_grant = 0
    warm_ratios = []
    for block in corpus["blocks"]:
        clients, cache, index = (block[field] for field in ("clients", "cache", "index"))
        baseline = visits.get((clients, cache, index, "postgresql"))
        control = baseline["requests"] if baseline else None
        for mode in MODES:
            visit = visits.get((clients, cache, index, mode))
            if visit is None:
                continue
            residency = visit["cache_prepared_ppm"]
            if not (residency >= 900000 if cache == "warm" else 500000 <= residency < 900000):
                raise ValueError(f"wrong cache cohort in {clients}/{cache}/{index}/{mode}")
            memory_peak = max(memory_peak, visit["memory_peak_bytes"])
            max_rss = max([max_rss, *(p["rss_hwm_kib"] for p in visit["backend_observations"])])
            max_wchar = max([max_wchar, *(p["wchar"] for p in visit["backend_observations"])])
            rows = visit["requests"]
            if len(visit["backend_observations"]) != clients:
                raise ValueError(f"wrong backend count in {clients}/{cache}/{index}/{mode}")
            effects[clients, cache, mode].append(rows)
            sequences = {}
            for i, row in enumerate(rows):
                if row["completion_ns"] != row["end_ns"] - row["start_ns"] or row["completion_ns"] <= 0:
                    raise ValueError(f"invalid request timestamps in {clients}/{cache}/{index}/{mode}/{i}")
                if row["sqlstate"] != "00000":
                    errors[mode, row["sqlstate"]] += 1
                if control is not None and mode != "postgresql":
                    fields = ("row_count", "rows_sha256", "types", "sqlstate", "transaction")
                    if any(row[field] != control[i][field] for field in fields):
                        parity_failures += 1
                evidence = receipt_fields(row.get("receipt", ""))
                check_receipt_sequence(row, evidence, sequences, f"{clients}/{cache}/{index}/{mode}/{i}")
                if mode == "qualified" and evidence.get("engine") not in ("postgresql", "duckdb"):
                    missing_receipts += 1
                delegated, false = check_receipt(mode, clients, row, evidence, calibration,
                                                 strict=strict_receipts)
                false_accepts += false
                native_scan = not delegated and evidence.get("provider_scans", "0") != "0"
                if delegated:
                    engagements[clients, cache, row["kind"]] += 1
                elif native_scan:
                    postgres_with_scans += 1
                if not false and (delegated or (strict_receipts and native_scan)):
                    workload = evidence["workload"].split(",")
                    largest_spill_grant = max(largest_spill_grant, int(workload[calibration["axes"].index("spill_bytes")]))
                if mode == "qualified" and not delegated:
                    refusals[clients, cache, row["kind"], evidence.get("reason", "unknown")] += 1
                if mode == "qualified" and clients == 1 and cache == "warm" and row["kind"] in ANALYTIC:
                    warm_controls += 1
                    delegates += delegated
            if mode == "qualified" and clients == 1 and cache == "warm" and control is not None:
                selected = median(row["completion_ns"] for row in rows if row["kind"] in ANALYTIC)
                native = median(row["completion_ns"] for row in control if row["kind"] in ANALYTIC)
                warm_ratios.append(selected / native)

    cells = {}
    exceeded = False
    for (clients, cache, mode), blocks in sorted(effects.items()):
        rows = [row for block in blocks for row in block]
        short = [row for row in rows if row["kind"] not in ANALYTIC]
        p95 = percentile(short, "completion_ns", .95)
        p99 = percentile(short, "completion_ns", .99)
        duration_ns = sum(max(row["end_ns"] for row in block) - min(row["start_ns"] for row in block)
                          for block in blocks)
        cell = {
            "blocks": len(blocks), "requests": len(rows),
            "successful_per_second": sum(row["sqlstate"] == "00000" for row in rows) * 1e9 / duration_ns,
            "short_p95_ns": p95, "short_p99_ns": p99,
            "per_shape": {
                kind: {
                    "first_row_p50_ns": percentile(group, "first_row_ns", .5),
                    "completion_p95_ns": percentile(group, "completion_ns", .95),
                    "completion_p99_ns": percentile(group, "completion_ns", .99),
                }
                for kind in sorted({row["kind"] for row in rows})
                for group in [[row for row in rows if row["kind"] == kind]]
            },
        }
        native_blocks = effects.get((clients, cache, "postgresql"), [])
        if mode != "postgresql":
            native_short = [row for block in native_blocks for row in block if row["kind"] not in ANALYTIC]
            for name, fraction, percent, absolute in OVERHEAD_LIMITS:
                actual = percentile(short, "completion_ns", fraction)
                reference = percentile(native_short, "completion_ns", fraction)
                delta = actual - reference
                passed = within_overhead(reference, actual, percent, absolute)
                cell[name + "_overhead"] = {"reference_ns": reference, "delta_ns": delta, "status": status(passed)}
                exceeded |= not passed
        cells[f"{clients}/{cache}/{mode}"] = cell

    ratio_bound = pair_bound(warm_ratios)
    spill_max = contract.SPILL_MAX_MIB * 1024 ** 2
    # PostgreSQL itself may spill on a native fallback. In that case the
    # backend total cannot identify DuckDB's writes, so require a separate bound.
    isolated_spill = controls.get("spill_isolation_verified") is True
    if isolated_spill:
        source = controls["spill_source"]
        writes = controls["stop"].get("all_writes_during_isolated_qualified_read", {})
        isolated_spill = (source["provider_tree_matches"] and source["verified"]
                          and set(writes) == {"literal", "bind"}
                          and all(0 <= count <= spill_max for count in writes.values())
                          and largest_spill_grant == 0
                          and not (postgres_with_scans or false_accepts))
    gates = {
        "matrix": "PASS", "result_type_sqlstate_parity": status(parity_failures == 0),
        "read_outcomes": status(not errors),
        "routing_receipt_coverage": status(missing_receipts == 0),
        "false_accepts": status(false_accepts == 0),
        "native_short_read_latency": status(not exceeded),
        "postgresql_memory": status(memory_peak <= contract.MEMORY_MAX),
        "duckdb_resident_upper_bound": status(True, max_rss <= contract.DUCKDB_MAX_MIB * 1024),
        "duckdb_spill_write_observation": (
            status(largest_spill_grant <= spill_max, largest_spill_grant > spill_max
                   or isolated_spill or max_wchar <= spill_max)
        ),
        "analytic_delegation_rate": status(2 * delegates >= warm_controls, warm_controls == 120),
        "analytic_paired_completion": status(ratio_bound is not None and ratio_bound < 1, ratio_bound is not None),
        "cancellation": cancellation_status(controls), "stop_restore": stop_status(controls, calibration.get("data_seal_sha256")),
    }
    configuration = calibration_configuration(calibration)
    if configuration is not None:
        if gates["cancellation"] == "PASS" and any(
                row.get("postgres_configuration") != configuration for row in controls["cancellations"]):
            gates["cancellation"] = "NOT_RUN"
        if gates["stop_restore"] == "PASS" and controls["stop"].get("postgres_configurations") != [configuration] * 3:
            gates["stop_restore"] = "NOT_RUN"
    overall = "FAIL" if "FAIL" in gates.values() else "NOT_RUN" if "NOT_RUN" in gates.values() else "PASS"
    return {
        "status": overall, "gates": gates, "completed_visits": len(visits), "expected_visits": len(visits),
        "cells": cells, "warm_analytic_selected": delegates, "warm_analytic_controls_observed": warm_controls,
        "upper_95pct_paired_ratio": ratio_bound, "parity_failures": parity_failures, "unexpected_delegations": false_accepts,
        "errors": {f"{mode}/{state}": count for (mode, state), count in errors.items()},
        "refusals": {f"{clients}/{cache}/{kind}/{reason}": count for (clients, cache, kind, reason), count in refusals.items()},
        "duckdb_selections": {f"{clients}/{cache}/{kind}": count for (clients, cache, kind), count in engagements.items()},
        "postgresql_results_after_provider_scan": postgres_with_scans, "missing_qualified_receipts": missing_receipts,
        "duckdb_maximum_declared_spill_bytes": largest_spill_grant,
        "memory_peak_bytes": memory_peak, "maximum_backend_rss_kib": max_rss, "maximum_backend_wchar": max_wchar,
    }


def latency_summary(rows):
    return {"requests": len(rows), "p50_ns": median(row["completion_ns"] for row in rows),
            "p95_ns": percentile(rows, "completion_ns", .95),
            "p99_ns": percentile(rows, "completion_ns", .99),
            "max_ns": max(row["completion_ns"] for row in rows)}


def slow_reads(block, visit, rows, limit=5):
    return [{"block": visit["index"], "request_index": row["index"], "worker": row["worker"],
             "kind": row["kind"], "request": block["queries"][row["index"]],
             "request_sha256": row["request_sha256"], "completion_ns": row["completion_ns"],
             "first_row_ns": row["first_row_ns"], "cache_prepared_ppm": visit["cache_prepared_ppm"]}
            for row in sorted(rows, key=lambda row: (-row["completion_ns"], row["index"]))[:limit]]


def layer_difference(higher, lower):
    return {name: {"delta_ns": higher[name] - lower[name],
                   "relative_pct": 100 * (higher[name] - lower[name]) / lower[name]}
            for name in ("p50_ns", "p95_ns", "p99_ns")}


def qualification_detail(corpus, observed, calibration, manifest):
    """Current full-run evidence; preserve the original pooled short-read gates."""
    visits = contract.validate_visits(corpus, observed, contract.object_sha256(manifest))
    expected_affinity = manifest["host"]["cpu_affinity"]
    expected_seal = calibration.get("data_seal_sha256")
    configuration = calibration_configuration(calibration)
    problems = []
    if not expected_seal or not expected_affinity:
        problems.append({"reason": "missing independently bound seal or backend CPU scope"})
    if configuration is not None and (manifest.get("postgres_configuration") != configuration or
            manifest.get("postgres_session_settings", []).count(work_mem_setting(calibration_work_mem(calibration))) != 1):
        problems.append({"reason": "run manifest differs from the fitted memory/I/O profile"})
    worker_counts = collections.Counter()
    per_visit = []
    cells = collections.defaultdict(list)
    by_block = {}
    for (clients, cache, index, mode), visit in visits.items():
        # The proof is collected on the actual timed backends after all timed
        # requests finish, with no change to the workload or the timing samples.
        backends = visit["backend_observations"]
        if len({backend.get("pid") for backend in backends}) != clients or any(not backend.get("pid") for backend in backends):
            problems.append({"clients": clients, "cache": cache, "block": index, "mode": mode,
                             "reason": "backend identity count differs"})
        if configuration is not None and {backend.get("worker") for backend in backends} != set(range(clients)):
            problems.append({"clients": clients, "cache": cache, "block": index, "mode": mode,
                             "reason": "prepared-plan evidence lacks the actual timed workers"})
        for backend in backends:
            worker_counts[mode] += 1
            valid = (contract.stock_baseline_valid(backend) if mode == "postgresql" else
                     contract.loaded_mode_valid(backend, mode, expected_seal))
            if not valid or backend.get("cpu_affinity") != expected_affinity:
                problems.append({"clients": clients, "cache": cache, "block": index, "mode": mode,
                                 "pid": backend.get("pid"), "configuration_valid": valid,
                                 "cpu_affinity": backend.get("cpu_affinity")})
            if configuration is not None and (backend.get("postgres_configuration") != configuration or
                                              backend.get("postgres_configuration_after") != configuration):
                problems.append({"clients": clients, "cache": cache, "block": index, "mode": mode,
                                 "pid": backend.get("pid"), "reason": "actual memory/I/O settings differ from calibration"})
            if configuration is not None:
                worker = backend.get("worker")
                expected = {name: [0, sum(row["kind"] == name and row["worker"] == worker
                                         for row in visit["requests"])] for name in contract.REQUEST_SIZES
                            if name != "analytic_literal"}
                if backend.get("prepared_plan_counts") != expected:
                    problems.append({"clients": clients, "cache": cache, "block": index, "mode": mode,
                                     "pid": backend.get("pid"), "reason": "actual prepared plan classes differ"})
        rows = visit["requests"]
        short = [row for row in rows if row["kind"] not in ANALYTIC]
        analytic = [row for row in rows if row["kind"] in ANALYTIC]
        block = corpus["blocks"][visit["ordinal"] // len(MODES)]
        require_block = (block["clients"], block["cache"], block["index"])
        if require_block != (clients, cache, index):
            raise ValueError("detailed report visit is outside its frozen block")
        short_stats = latency_summary(short)
        per_visit.append({"clients": clients, "cache": cache, "block": index, "mode": mode,
                          "ordinal": visit["ordinal"], "short": short_stats, "analytic": latency_summary(analytic),
                          "analytic_delegated": sum(receipt_fields(row.get("receipt", "")).get("engine") == "duckdb"
                                                    for row in analytic),
                          "cache_prepared_ppm": visit["cache_prepared_ppm"],
                          "slowest_short_reads": slow_reads(block, visit, short),
                          "slowest_analytic_reads": slow_reads(block, visit, analytic, limit=3)})
        cells[clients, cache, mode].extend(short)
        by_block[clients, cache, index, mode] = short_stats

    summaries = {key: latency_summary(rows) for key, rows in cells.items()}
    comparisons = (("off", "postgresql"), ("shadow", "postgresql"), ("qualified", "postgresql"),
                   ("shadow", "off"), ("qualified", "off"), ("qualified", "shadow"))
    layers = {}
    for clients, cache in contract.CELLS:
        layer = {}
        for higher, lower in comparisons:
            stats = layer_difference(summaries[clients, cache, higher], summaries[clients, cache, lower])
            deltas = [by_block[clients, cache, index, higher]["p50_ns"] -
                      by_block[clients, cache, index, lower]["p50_ns"] for index in range(contract.BLOCKS_PER_CELL)]
            layer[f"{higher}_over_{lower}"] = {"comparison": "total_over_stock" if lower == "postgresql" else "loaded_mode_delta",
                                               "pooled": stats, "block_median_deltas_ns": deltas}
        layers[f"{clients}/{cache}"] = layer
    baseline = {"status": "PASS" if not problems else "UNQUALIFIED", "worker_counts": dict(worker_counts),
                "expected_cpu_affinity": expected_affinity, "violations": problems}
    return {"baseline_identity": baseline, "stock_baseline": "postgresql (no extension preloads or GUCs)",
            "short_read_limits": {name: {"absolute_ns": absolute, "relative_pct": percent}
                                  for name, _, percent, absolute in OVERHEAD_LIMITS},
            "per_visit": per_visit, "cell_layer_comparisons": layers}


def archive_report(path, expected_sha256):
    if contract.file_sha256(path) != expected_sha256:
        raise ValueError("archived evidence checksum does not match")
    with tarfile.open(path, "r:gz") as archive:
        def read(suffix):
            members = [member for member in archive.getmembers()
                       if member.name.endswith(suffix) and member.isfile()]
            if len(members) != 1:
                raise ValueError(f"missing or duplicate archived member: {suffix}")
            with archive.extractfile(members[0]) as stream:
                return stream.read()

        corpus = json.loads(read("frozen/corpus.json"))
        first = read("confirmation.jsonl")
        resume = read("/resume/suffix.jsonl")
        if first.count(b"\n") != 101 or resume.count(b"\n") != 91:
            raise ValueError("unexpected archived confirmation split")
        if first + resume != read("/resume/combined.jsonl"):
            raise ValueError("combined observations differ from the original and the resumed suffix")
        observed = contract.load_jsonl(first) + contract.load_jsonl(resume)
        calibration = json.loads(read("/calibration-used.json"))
        controls = json.loads(read("/controls.json"))
    return summarize(corpus, observed, calibration, controls)


def sealed_report(directory, expected_sha256):
    seal = directory / "seal.json"
    if contract.file_sha256(seal) != expected_sha256:
        raise ValueError("run seal checksum does not match")
    files = ("manifest.json", "corpus.json", "calibration.json", "visits.jsonl", "controls.json")
    contract.check_seal(directory, json.loads(seal.read_text()), files)
    manifest = json.loads((directory / "manifest.json").read_text())
    if (manifest["schema"] not in (contract.LEGACY_RUN_SCHEMA, contract.PREVIOUS_RUN_SCHEMA, contract.RUN_SCHEMA) or manifest["purpose"] != "confirmation"
            or contract.file_sha256(directory / "corpus.json") != manifest["corpus"]
            or contract.file_sha256(directory / "calibration.json") != manifest["calibration"]):
        raise ValueError("sealed inputs differ from the run manifest")
    corpus = json.loads((directory / "corpus.json").read_text())
    visits = contract.load_jsonl((directory / "visits.jsonl").read_bytes())
    calibration = json.loads((directory / "calibration.json").read_text())
    report = summarize(
        corpus, visits, calibration,
        json.loads((directory / "controls.json").read_text()),
        contract.object_sha256(manifest), strict_receipts=manifest["schema"] == contract.RUN_SCHEMA,
    )
    if manifest["schema"] in (contract.PREVIOUS_RUN_SCHEMA, contract.RUN_SCHEMA):
        report.update(qualification_detail(corpus, visits, calibration, manifest))
        if report["baseline_identity"]["status"] != "PASS":
            report["observed_gate_status"] = report["status"]
            report["status"] = "UNQUALIFIED"
    report["run_manifest"] = manifest
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for command, desc in (("archive", "replay historical pinned evidence"), ("run", "verify a sealed run")):
        input_parser = sub.add_parser(command, help=desc)
        input_parser.add_argument("input", type=Path)
        input_parser.add_argument("sha256", help="previously recorded archive or seal digest")
    args = parser.parse_args()
    operation = archive_report if args.command == "archive" else sealed_report
    try:
        result = operation(args.input, args.sha256)
    except (KeyError, OSError, TypeError, ValueError, tarfile.TarError) as error:
        parser.exit(2, f"{parser.prog}: {error}\n")
    print(json.dumps(result, indent=2, allow_nan=False))
    return 0 if result["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
