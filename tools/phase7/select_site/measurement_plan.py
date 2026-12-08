"""Pair and lane order for measured-site comparisons."""

import os
import random

FORMS = ("literal", "bind")
LANES = ("native", "adopt")
CONFIRMATION_VALUES = (385001, 710001)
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
            any(type(cpu) is not int or cpu < 0 for cpu in value) or sorted(set(value)) != value):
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


def measurement_groups(affinity=None):
    if affinity is None:
        return GROUPS
    return tuple(group for group in GROUPS if group[2] < len(affinity))


def group_name(form, instance, sessions):
    return f"{form}-{instance}-{sessions}s"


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


def instance_confirmation_plan(affinity=None):
    return instance_plan(CONFIRMATION_VALUES, 6, random.Random(97581397), affinity)
