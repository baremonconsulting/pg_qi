"""Pair and lane order for measured-site comparisons."""

import os
import random

FORMS = ("literal", "bind")
LANES = ("native", "adopt")
CONFIRMATION_VALUES = (385001, 710001)
FIT_VALUES = (190001, 580001, 840001)
# PQ-98: independent cohorts around the original, untouched QIB-06 inputs.
# Each cohort receives the same number of pairs and retains the original
# interval/sign-test gates. Earlier broad-window attempts remain FAIL.
GROUPED_COHORTS = {
    "low": {"training": (345001, 375001, 420001),
            "validation": (360001, 390001, 405001),
            "confirmation": (385001, 392001)},
    "high": {"training": (665001, 700001, 755001),
             "validation": (680001, 715001, 740001),
             "confirmation": (710001, 718001)},
}
GROUPED_CONTROL_VALUE = 375001
INSTANCES = ("fresh", "reused", "reinitialized")
# Connected sessions while a lane runs, and the instance classes measured under that load. A long-lived client of a
# four-session server creates its private instance once and then reuses it; no budget change reinitialises it.
SESSIONS = {1: INSTANCES, 4: ("fresh", "reused")}
GROUPS = tuple((instance, form, sessions) for sessions, instances in SESSIONS.items()
               for instance in instances for form in FORMS)
PROFILE_SCHEMA = "pg_qi.select_site.v4"


def backend_affinity(wire):
    """Observe the running PostgreSQL backend's Linux CPU affinity before measuring it."""
    from protocol import one_value

    pid = int(one_value(wire, "SELECT pg_backend_pid()"))
    return parse_affinity(sorted(os.sched_getaffinity(pid)))


def parse_affinity(value):
    if (not isinstance(value, list) or len(value) < 2 or
            any(type(cpu) is not int or not 0 <= cpu <= 2147483647 for cpu in value) or sorted(set(value)) != value):
        raise ValueError(f"qualification requires a known backend affinity with a spare CPU: {value!r}")
    return tuple(value)


def calibration_affinity(calibration):
    # Historical v4 calibrations always measured both session groups.
    return parse_affinity(calibration["cpu_affinity"]) if "cpu_affinity" in calibration else None


def sample_affinity(rows):
    observed = {calibration_affinity(row) for row in rows}
    if len(observed) != 1:
        raise ValueError("sample rows must share the same backend CPU affinity")
    return observed.pop()


def sample_family(rows):
    families = {row.get("family", "triple") for row in rows}
    if len(families) != 1 or not families <= {"triple", "grouped"}:
        raise ValueError("sample rows must share the same measured SQL family")
    return families.pop()


def phase_inputs(family, phase):
    if family == "triple":
        return CONFIRMATION_VALUES if phase == "confirmation" else FIT_VALUES
    if family == "grouped":
        return tuple(value for cohort in GROUPED_COHORTS.values() for value in cohort[phase])
    raise ValueError(f"unknown measured family {family!r}")


def grouped_cohort(value):
    for name, phases in GROUPED_COHORTS.items():
        if type(value) is int and min(phases["training"]) <= value <= max(phases["training"]):
            return name
    raise ValueError(f"input {value!r} is outside the prospective grouped cohorts")


def sample_profile(row, family):
    cohort = row.get("cohort")
    if family == "grouped":
        if cohort != grouped_cohort(row["input"]):
            raise ValueError("grouped sample differs from its frozen cohort")
    elif cohort is not None:
        raise ValueError("unexpected cohort in scalar measurement")
    return row["instance"], row["form"], row["sessions"], cohort


def expected_grouped_descriptor():
    # The source carrier and a prepared measurement directory use the same
    # frozen SQL/descriptor module (the latter contains a verified copy).
    try:
        from grouped_subject import GROUPED_DESCRIPTOR
    except ModuleNotFoundError:
        from tests.phase7.select_carrier.grouped_subject import GROUPED_DESCRIPTOR
    return [[name.decode(), oid, typmod, fmt] for name, oid, typmod, fmt in GROUPED_DESCRIPTOR]


def grouped_descriptor(rows):
    """The multi-row family requires complete, matching typed results in every pair."""
    if not rows:
        raise ValueError("empty grouped samples")
    descriptor = expected_grouped_descriptor()
    pairs = {}
    for row in rows:
        result = row["result"]
        sample_profile(row, "grouped")
        if (row.get("family") != "grouped" or row["descriptor"] != descriptor or not isinstance(result, dict) or
                type(result.get("row_count")) is not int or not 1 <= result["row_count"] <= 65537 or
                result.get("sqlstate") != "00000" or result.get("transaction") != "I" or
                result.get("command_tag") != f"SELECT {result.get('row_count')}" or
                not isinstance(result.get("rows_sha256"), str) or len(result["rows_sha256"]) != 64 or
                any(char not in "0123456789abcdef" for char in result["rows_sha256"])):
            raise ValueError("grouped sample has an incompatible descriptor or result")
        block = pairs.setdefault(row["block"], {})
        if row["lane"] in block:
            raise ValueError("duplicate grouped measurement lane")
        block[row["lane"]] = row
    for pair in pairs.values():
        if set(pair) != set(LANES):
            raise ValueError("incomplete grouped measurement pair")
        left, right = pair["native"], pair["adopt"]
        if any(left[key] != right[key] for key in ("input", "form", "instance", "sessions", "cohort", "result")):
            raise ValueError("grouped measurement pair differs in input or ordered rows")
    return descriptor


def measurement_groups(affinity=None):
    if affinity is None:
        return GROUPS
    return tuple(group for group in GROUPS if group[2] < len(affinity))


def measurement_profiles(affinity=None, family="triple"):
    cohorts = tuple(GROUPED_COHORTS) if family == "grouped" else (None,)
    return tuple((*group, cohort) for group in measurement_groups(affinity) for cohort in cohorts)


def group_name(form, instance, sessions, cohort=None):
    name = f"{form}-{instance}-{sessions}s"
    return name if cohort is None else f"{name}-{cohort}"


def instance_plan(values, repeats, randomizer, affinity=None):
    pairs = [(instance, form, sessions, value) for instance, form, sessions in GROUPS
             for value in values for _ in range(repeats)]
    randomizer.shuffle(pairs)
    for instance, form, sessions, value in pairs:
        lanes = list(LANES)
        randomizer.shuffle(lanes)
        # Consume the same shuffle draws even when a group has no spare CPU.
        if affinity is None or sessions < len(affinity):
            yield instance, form, sessions, value, lanes


def instance_confirmation_plan(affinity=None, family="triple"):
    return instance_plan(phase_inputs(family, "confirmation"), 6, random.Random(97581397), affinity)
