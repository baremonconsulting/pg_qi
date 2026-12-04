"""Pair and lane order for measured-site comparisons."""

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


def group_name(form, instance, sessions):
    return f"{form}-{instance}-{sessions}s"


def plan_pairs(values, repeats, randomizer):
    pairs = [(form, value) for form in FORMS for value in values for _ in range(repeats)]
    randomizer.shuffle(pairs)
    for form, value in pairs:
        lanes = list(LANES)
        randomizer.shuffle(lanes)
        yield form, value, lanes


def confirmation_plan():
    return plan_pairs(CONFIRMATION_VALUES, 6, random.Random(97581397))


def instance_plan(values, repeats, randomizer):
    pairs = [(instance, form, sessions, value) for instance, form, sessions in GROUPS
             for value in values for _ in range(repeats)]
    randomizer.shuffle(pairs)
    for instance, form, sessions, value in pairs:
        lanes = list(LANES)
        randomizer.shuffle(lanes)
        yield instance, form, sessions, value, lanes


def instance_confirmation_plan():
    return instance_plan(CONFIRMATION_VALUES, 6, random.Random(97581397))
