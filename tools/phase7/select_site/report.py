"""Check untouched confirmation pairs against the frozen profile."""

import json
import math
import sys
from pathlib import Path
from statistics import median

root = Path(sys.argv[1])
calibration = json.loads((root / "calibration.json").read_text())
rows = json.loads((root / "confirmation-samples.json").read_text())
report = {}
for form, profile in calibration["profiles"].items():
    pairs = {}
    for row in rows:
        if row["form"] == form:
            pairs.setdefault(row["block"], {})[row["lane"]] = row
    ratios = []
    latency = {key: [] for key in ("native", "adopt")}
    covered = 0
    for pair in pairs.values():
        native, adopt = pair["native"], pair["adopt"]
        assert native["input"] == adopt["input"] and native["result"] == adopt["result"], pair
        receipt = dict(field.split("=", 1) for field in adopt["witness"].split(";"))
        assert receipt["engine"] == "duckdb" and receipt["provider_scans"] == "1", receipt
        assert receipt["profile"] == f"{form}-{calibration['sample_sha256'][:16]}", receipt
        workload = list(map(int, receipt["workload"].split(",")))
        assert len(workload) == len(profile["lower"])
        assert all(lo <= current <= hi for current, lo, hi in zip(workload, profile["lower"], profile["upper"])), receipt
        in_interval = True
        for lane, row in pair.items():
            index = 0 if lane == "native" else 2
            latency[lane].append(row)
            for metric, bounds in profile["latency"].items():
                in_interval &= bounds[index] <= row[metric] * 1e6 <= bounds[index + 1]
        covered += in_interval
        ratios.append(adopt["completion_ms"] / native["completion_ms"])
    trials = len(pairs)
    one_sided_rank = next(rank for rank in range(1, trials + 1)
                          if sum(math.comb(trials, k) for k in range(rank, trials + 1)) / (2 ** trials) <= .05)
    ratio_bound = sorted(ratios)[one_sided_rank - 1]
    assert ratio_bound < 1, (form, ratios)
    assert covered == trials, (form, covered, trials)
    report[form] = {
        "confirmed_pairs": trials,
        "confirmed_interval_hits": covered,
        "upper_95pct_median_paired_ratio": ratio_bound,
        "median_paired_ratio": median(ratios),
        "latency_ms": {lane: {metric: median(row[metric] for row in observations)
                              for metric in profile["latency"]}
                       for lane, observations in latency.items()},
        "minimum_cache_ppm": min(pair["adopt"]["cache_ppm"] for pair in pairs.values()),
        # A simple-protocol literal is parsed inside its measured interval. The Bind form's statement is parsed
        # before it, once per backend, so its Parse is reported here, alone and added to completion.
        "parse_ms": None if form == "literal" else {
            lane: median(row["parse_ms"] for row in observations) for lane, observations in latency.items()},
        "completion_with_parse_ms": None if form == "literal" else {
            lane: median(row["completion_ms"] + row["parse_ms"] for row in observations)
            for lane, observations in latency.items()},
    }
(root / "confirmation-report.json").write_text(json.dumps(report, indent=2) + "\n")
print(json.dumps(report, indent=2))
