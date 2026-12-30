"""Check untouched confirmation pairs against the frozen profile."""

import hashlib
import json
import math
import sys
from pathlib import Path
from statistics import median

from margin_evidence import stage_summary
from measurement_plan import (GROUPED_COHORTS, LANES, PROFILE_SCHEMA, calibration_affinity, group_name, grouped_descriptor,
                              instance_confirmation_plan, measurement_profiles, sample_affinity, sample_family, sample_profile)
from seal_binding import binding_family, read_binding, sample_binding


class ConfirmationFailed(Exception):
    """A complete confirmation did not reproduce a qualified benefit."""


class ConfirmationPerformanceFailed(ConfirmationFailed):
    """All confirmation groups were checked, but one or more timing gates failed."""

    def __init__(self, violations, groups):
        super().__init__(violations[0])
        self.violations = violations
        self.groups = groups


def pair_samples(rows, affinity=None, family="triple"):
    if not isinstance(rows, list):
        raise ValueError("confirmation samples must be an array")
    expected = {
        (block, instance, form, sessions, lane): value
        for block, (instance, form, sessions, value, lanes) in enumerate(instance_confirmation_plan(affinity, family))
        for lane in lanes
    }
    pairs = {}
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("confirmation sample must be an object")
        block, form, lane = row["block"], row["form"], row["lane"]
        instance, sessions = row.get("instance"), row.get("sessions")
        key = (block, instance, form, sessions, lane)
        if type(block) is not int or key not in expected:
            raise ValueError(f"unplanned confirmation sample {key!r}")
        if key in seen:
            raise ValueError(f"duplicate confirmation sample {key!r}")
        if type(row["input"]) is not int or row["input"] != expected[key]:
            raise ValueError(f"wrong input for confirmation sample {key!r}")
        seen.add(key)
        _, _, _, cohort = sample_profile(row, family)
        group = group_name(form, instance, sessions, cohort)
        pairs.setdefault(group, {}).setdefault(block, {})[lane] = row
    missing = expected.keys() - seen
    if missing:
        raise ValueError(f"missing {len(missing)} confirmation samples, starting with {min(missing)!r}")
    if sample_affinity(rows) != affinity:
        raise ValueError("confirmation samples use a different backend CPU affinity than calibration")
    return pairs


def profiles(calibration):
    suffix = calibration["sample_sha256"][:16]
    groups = {}
    windows = calibration["windows"]
    family = calibration.get("family", "triple")
    for instance, form, sessions, cohort in measurement_profiles(calibration_affinity(calibration), family):
        group = group_name(form, instance, sessions, cohort)
        name = f"{group}-{suffix}"
        profile = windows[name]
        if (profile["form"], profile["instance"], profile["sessions"]) != (form, instance, sessions):
            raise ValueError(f"{name} has a different calibrated instance, SQL form or session load")
        if profile.get("cohort") != cohort:
            raise ValueError(f"{name} has a different calibrated cohort")
        groups[group] = name, form, profile
    if len(groups) != len(windows):
        raise ValueError("unexpected calibration profiles")
    return groups


def confirm(calibration, rows):
    # Calibrations are per instance class, SQL form and session load (PQ-86); the per-form ones before it have no schema.
    if calibration.get("schema") != PROFILE_SCHEMA:
        raise ValueError("unsupported calibration schema")
    family = calibration.get("family", "triple")
    samples = pair_samples(rows, calibration_affinity(calibration), family)
    if sample_binding(rows) != calibration.get("data_seal_sha256"):
        raise ValueError("confirmation samples use a different data seal from calibration")
    if sample_family(rows) != family:
        raise ValueError("confirmation samples use a different measured SQL family")
    if family == "grouped" and grouped_descriptor(rows) != calibration["descriptor"]:
        raise ValueError("confirmation result descriptor differs from the fitted family")
    if family == "grouped" and calibration.get("cohorts") != {
            key: {phase: list(values) for phase, values in cohort.items()} for key, cohort in GROUPED_COHORTS.items()}:
        raise ValueError("grouped calibration differs from the frozen cohort plan")
    # Confirmation is independent of the calibration only on inputs that neither fitted nor validated it.
    reused = sorted(set(calibration["calibration_inputs"]) & {row["input"] for row in rows})
    if reused:
        raise ValueError(f"confirmation reuses calibration inputs {reused}")
    report = {}
    violations = []
    for group, (profile_id, form, profile) in profiles(calibration).items():
        pairs = samples[group]
        ratios = []
        latency = {lane: [] for lane in LANES}
        covered = 0
        for block, pair in pairs.items():
            native, adopt = pair["native"], pair["adopt"]
            if native["result"] != adopt["result"]:
                raise ConfirmationFailed(f"{group} block {block} returned different rows")
            receipt = dict(field.split("=", 1) for field in adopt["witness"].split(";"))
            if receipt["engine"] != "duckdb" or receipt["provider_scans"] != "1":
                raise ConfirmationFailed(f"{group} block {block} missed the expected DuckDB scan")
            if receipt["profile"] != profile_id:
                raise ConfirmationFailed(f"{group} block {block} selected the wrong profile")
            workload = list(map(int, receipt["workload"].split(",")))
            lower, upper = profile["lower"], profile["upper"]
            if len(workload) != len(lower) or len(workload) != len(upper):
                raise ValueError(f"{group} block {block} has the wrong workload dimensions")
            if any(not lo <= current <= hi for current, lo, hi in zip(workload, lower, upper)):
                raise ConfirmationFailed(f"{group} block {block} fell outside the fitted workload")
            in_interval = True
            for lane, row in pair.items():
                index = 0 if lane == "native" else 2
                latency[lane].append(row)
                for metric, bounds in profile["latency"].items():
                    observed = row[metric]
                    if not math.isfinite(observed) or observed <= 0:
                        raise ValueError(f"invalid {metric} in {group} block {block}, lane {lane}")
                    in_interval &= bounds[index] <= observed * 1e6 <= bounds[index + 1]
            covered += in_interval
            ratios.append(adopt["completion_ms"] / native["completion_ms"])
        trials = len(pairs)
        one_sided_rank = next(rank for rank in range(1, trials + 1)
                              if sum(math.comb(trials, k) for k in range(rank, trials + 1)) / (2 ** trials) <= .05)
        ratio_bound = sorted(ratios)[one_sided_rank - 1]
        if ratio_bound >= 1:
            violations.append(f"{group} upper paired-ratio bound {ratio_bound:.6g} is not below one")
        if covered != trials:
            violations.append(f"{group} covered {covered} of {trials} planned pairs")
        report[group] = {
            "confirmed_pairs": trials,
            "confirmed_interval_hits": covered,
            "upper_95pct_median_paired_ratio": ratio_bound,
            "median_paired_ratio": median(ratios),
            "latency_ms": {lane: {metric: median(row[metric] for row in observations)
                                  for metric in profile["latency"]}
                           for lane, observations in latency.items()},
            "minimum_cache_ppm": min(pair["adopt"]["cache_ppm"] for pair in pairs.values()),
            # The Bind form parses once per backend before its measured interval.
            "parse_ms": None if form == "literal" else {
                lane: median(row["parse_ms"] for row in observations) for lane, observations in latency.items()},
            "completion_with_parse_ms": None if form == "literal" else {
                lane: median(row["completion_ms"] + row["parse_ms"] for row in observations)
                for lane, observations in latency.items()},
            # Proposal, provider startup and execution, conversion and delivery inside each compared latency.
            "stages_ms": stage_summary([row for pair in pairs.values() for row in pair.values()]),
        }
    if violations:
        raise ConfirmationPerformanceFailed(violations, report)
    return report


def main(root):
    outcome = {}
    try:
        calibration_source = (root / "calibration.json").read_bytes()
        sample_source = (root / "confirmation-samples.json").read_bytes()
        outcome = {"calibration_sha256": hashlib.sha256(calibration_source).hexdigest(),
                   "confirmation_sha256": hashlib.sha256(sample_source).hexdigest()}
        calibration = json.loads(calibration_source)
        rows = json.loads(sample_source)
        if (root / "seal-binding.json").is_file() or "data_seal_sha256" in calibration:
            binding = read_binding(root)
            if binding["binding_sha256"] != calibration.get("data_seal_sha256"):
                raise ValueError("confirmation data seal differs from the measurement binding")
            if binding_family(binding) != calibration.get("family", "triple"):
                raise ValueError("confirmation family differs from its data seal")
        report = confirm(calibration, rows)
    except ConfirmationPerformanceFailed as error:
        # A failed confirmation is retained separately from the successful
        # report. The later groups were checked as well as the first miss.
        outcome.update(status="PERFORMANCE_FAIL", violations=error.violations, groups=error.groups)
        (root / "confirmation-outcome.json").write_text(json.dumps(outcome, indent=2) + "\n")
        print(f"Confirmation failed: {error}", file=sys.stderr)
        return 1
    except ConfirmationFailed as error:
        outcome.update(status="GATE_FAIL", reason=str(error))
        (root / "confirmation-outcome.json").write_text(json.dumps(outcome, indent=2) + "\n")
        print(f"Confirmation failed: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
        print(f"Invalid confirmation input: {error}", file=sys.stderr)
        return 2
    rendered = json.dumps(report, indent=2)
    (root / "confirmation-report.json").write_text(rendered + "\n")
    outcome.update(status="PASS", violations=[])
    (root / "confirmation-outcome.json").write_text(json.dumps(outcome, indent=2) + "\n")
    print(rendered)
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))
