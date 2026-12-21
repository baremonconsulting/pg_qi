"""Held-out margin and stage evidence for the measured site.

The decision rule is fixed here before any measurement: a calibrated group passes only when, for each latency
measure, more than half of its independent held-out pairs meet the window's saving, by a one-sided exact sign test
at MARGIN_CONFIDENCE. A pair meets the saving when the provider's latency plus the absolute margin is below the
native latency less the relative margin, the comparison qi_benefit_model.c makes on interval bounds.
"""

from math import comb
from statistics import median

MARGIN_CONFIDENCE = .95
STAGES = ("planner_ns", "qualification_ns", "transport_ns", "provider_ns", "materialise_ns", "delivery_ns",
          "first_row_ns", "run_ns")
# Stages that only a routed read has. With routing off pg_qi still times its own decision (qualification_ns).
PROVIDER_STAGES = ("transport_ns", "provider_ns", "materialise_ns")
ROUTED_STAGES = ("qualification_ns",) + PROVIDER_STAGES


def nanoseconds(milliseconds):
    return round(milliseconds * 1_000_000)


def saving_met(native_ms, provider_ms, absolute_ns, margin_ppm):
    """Integer form of qi_saving_exceeds_margin for one held-out pair."""
    return (nanoseconds(provider_ms) + absolute_ns) * 1_000_000 < nanoseconds(native_ms) * (1_000_000 - margin_ppm)


def sign_test_p(pairs, wins):
    """Probability of at least `wins` wins in `pairs` fair coin flips."""
    return sum(comb(pairs, k) for k in range(wins, pairs + 1)) / 2 ** pairs


def heldout_margin(pairs, metric, absolute_ns, margin_ppm):
    """Count the held-out pairs, keyed by block with both lanes, that meet the saving for one measure."""
    wins = sum(saving_met(pair["native"][metric], pair["adopt"][metric], absolute_ns, margin_ppm)
               for pair in pairs.values())
    return {"pairs": len(pairs), "wins": wins, "sign_test_p": sign_test_p(len(pairs), wins)}


def confirmed(margin):
    return margin["pairs"] > 0 and margin["sign_test_p"] < 1 - MARGIN_CONFIDENCE


def fields(raw):
    return dict(field.split("=", 1) for field in raw.split(";"))


def stage_times(row):
    """Check that a sample's stage report belongs to its run and lies inside its client-observed completion.

    Returns the stage times in nanoseconds, None where the stage did not run.
    """
    raw = row.get("stages")
    if not isinstance(raw, str):
        raise ValueError(f"block {row.get('block')} lane {row.get('lane')} has no stage report")
    observed = fields(raw)
    if observed.get("version") != "1" or observed.get("sqlstate") != "00000":
        raise ValueError(f"unexpected stage report {raw!r}")
    times = {stage: None if observed[stage] == "na" else int(observed[stage]) for stage in STAGES}
    if not times["run_ns"] or times["run_ns"] > nanoseconds(row["completion_ms"]):
        raise ValueError(f"stage run {raw!r} is not inside completion {row['completion_ms']} ms")
    if not times["first_row_ns"] or times["first_row_ns"] > times["run_ns"] or not times["delivery_ns"]:
        raise ValueError(f"stage report {raw!r} lacks first-row or delivery time")
    if not times["planner_ns"]:
        raise ValueError(f"stage report {raw!r} lacks planning time")
    if row["lane"] == "adopt":
        receipt = fields(row["witness"])
        if observed["receipt_sequence"] != receipt.get("sequence"):
            raise ValueError(f"stage report {raw!r} belongs to another receipt than {row['witness']!r}")
        if any(not times[stage] for stage in ROUTED_STAGES) or times["materialise_ns"] > times["provider_ns"]:
            raise ValueError(f"routed stage report {raw!r} lacks a provider stage")
    elif observed["receipt_sequence"] != "0" or any(times[stage] for stage in PROVIDER_STAGES):
        raise ValueError(f"native stage report {raw!r} names a provider stage")
    return times


def stage_summary(rows):
    """Median stage times in milliseconds by lane, and the client time outside the server run."""
    summary = {}
    for lane in sorted({row["lane"] for row in rows}):
        observed = [(row, stage_times(row)) for row in rows if row["lane"] == lane]
        summary[lane] = {
            stage.removesuffix("_ns") + "_ms": median(times[stage] or 0 for _, times in observed) / 1e6
            for stage in STAGES
        }
        summary[lane]["outside_run_ms"] = median(
            nanoseconds(row["completion_ms"]) - times["run_ns"] for row, times in observed) / 1e6
    return summary
