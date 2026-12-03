"""Pair and lane order for measured-site comparisons."""

import random

FORMS = ("literal", "bind")
LANES = ("native", "adopt")
CONFIRMATION_VALUES = (385001, 710001)
INSTANCES = ("fresh", "reused", "reinitialized")
PROFILE_SCHEMA = "pg_qi.select_site.v2"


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
    pairs = [(instance, form, value) for instance in INSTANCES
             for form in FORMS for value in values for _ in range(repeats)]
    randomizer.shuffle(pairs)
    for instance, form, value in pairs:
        lanes = list(LANES)
        randomizer.shuffle(lanes)
        yield instance, form, value, lanes


def instance_confirmation_plan():
    return instance_plan(CONFIRMATION_VALUES, 6, random.Random(97581397))
