"""Check untouched confirmation pairs against the frozen profile."""

import json
import math
import sys
from pathlib import Path
from statistics import median

from measurement_plan import FORMS, LANES, confirmation_plan


class ConfirmationFailed(Exception):
    """A complete confirmation did not reproduce a qualified benefit."""


def pair_samples(rows):
    if not isinstance(rows, list):
        raise ValueError("confirmation samples must be an array")
    expected = {
        (block, form, lane): value
        for block, (form, value, lanes) in enumerate(confirmation_plan())
        for lane in lanes
    }
    pairs = {form: {} for form in FORMS}
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("confirmation sample must be an object")
        block, form, lane = row["block"], row["form"], row["lane"]
        key = (block, form, lane)
        if type(block) is not int or key not in expected:
            raise ValueError(f"unplanned confirmation sample {key!r}")
        if key in seen:
            raise ValueError(f"duplicate confirmation sample {key!r}")
        if type(row["input"]) is not int or row["input"] != expected[key]:
            raise ValueError(f"wrong input for confirmation sample {key!r}")
        seen.add(key)
        pairs[form].setdefault(block, {})[lane] = row
    missing = expected.keys() - seen
    if missing:
        raise ValueError(f"missing {len(missing)} confirmation samples, starting with {min(missing)!r}")
    return pairs


def confirm(calibration, rows):
    samples = pair_samples(rows)
    if set(calibration["profiles"]) != set(FORMS):
        raise ValueError("calibration profiles do not match the confirmation forms")
    report = {}
    for form in FORMS:
        profile = calibration["profiles"][form]
        pairs = samples[form]
        ratios = []
        latency = {lane: [] for lane in LANES}
        covered = 0
        for block, pair in pairs.items():
            native, adopt = pair["native"], pair["adopt"]
            if native["result"] != adopt["result"]:
                raise ConfirmationFailed(f"{form} block {block} returned different rows")
            receipt = dict(field.split("=", 1) for field in adopt["witness"].split(";"))
            if receipt["engine"] != "duckdb" or receipt["provider_scans"] != "1":
                raise ConfirmationFailed(f"{form} block {block} missed the expected DuckDB scan")
            if receipt["profile"] != f"{form}-{calibration['sample_sha256'][:16]}":
                raise ConfirmationFailed(f"{form} block {block} selected the wrong profile")
            workload = list(map(int, receipt["workload"].split(",")))
            lower, upper = profile["lower"], profile["upper"]
            if len(workload) != len(lower) or len(workload) != len(upper):
                raise ValueError(f"{form} block {block} has the wrong workload dimensions")
            if any(not lo <= current <= hi for current, lo, hi in zip(workload, lower, upper)):
                raise ConfirmationFailed(f"{form} block {block} fell outside the fitted workload")
            in_interval = True
            for lane, row in pair.items():
                index = 0 if lane == "native" else 2
                latency[lane].append(row)
                for metric, bounds in profile["latency"].items():
                    observed = row[metric]
                    if not math.isfinite(observed) or observed <= 0:
                        raise ValueError(f"invalid {metric} in {form} block {block}, lane {lane}")
                    in_interval &= bounds[index] <= observed * 1e6 <= bounds[index + 1]
            covered += in_interval
            ratios.append(adopt["completion_ms"] / native["completion_ms"])
        trials = len(pairs)
        one_sided_rank = next(rank for rank in range(1, trials + 1)
                              if sum(math.comb(trials, k) for k in range(rank, trials + 1)) / (2 ** trials) <= .05)
        ratio_bound = sorted(ratios)[one_sided_rank - 1]
        if ratio_bound >= 1:
            raise ConfirmationFailed(f"{form} upper paired-ratio bound {ratio_bound:.6g} is not below one")
        if covered != trials:
            raise ConfirmationFailed(f"{form} covered {covered} of {trials} planned pairs")
        report[form] = {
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
        }
    return report


def main(root):
    try:
        calibration = json.loads((root / "calibration.json").read_text())
        rows = json.loads((root / "confirmation-samples.json").read_text())
        report = confirm(calibration, rows)
    except ConfirmationFailed as error:
        print(f"Confirmation failed: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
        print(f"Invalid confirmation input: {error}", file=sys.stderr)
        return 2
    rendered = json.dumps(report, indent=2)
    (root / "confirmation-report.json").write_text(rendered + "\n")
    print(rendered)
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))
