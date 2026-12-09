"""Pair and lane order for measured-site comparisons."""

import random

FORMS = ("literal", "bind")
LANES = ("native", "adopt")
CONFIRMATION_VALUES = (385001, 710001)


def plan_pairs(values, repeats, randomizer):
    pairs = [(form, value) for form in FORMS for value in values for _ in range(repeats)]
    randomizer.shuffle(pairs)
    for form, value in pairs:
        lanes = list(LANES)
        randomizer.shuffle(lanes)
        yield form, value, lanes


def confirmation_plan():
    return plan_pairs(CONFIRMATION_VALUES, 6, random.Random(97581397))
