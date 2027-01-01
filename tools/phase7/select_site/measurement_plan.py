"""Pair and lane order for measured-site comparisons."""

import copy
import json
import os
import random
import re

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
DEFAULT_WORK_MEM_KB = 4096
WORK_MEM_PROFILES = (DEFAULT_WORK_MEM_KB, 65536)
# Record the memory and I/O inputs independently of the runtime identity in
# the routing receipt. The optional I/O worker settings vary by PG major.
PROFILE_GUCS = ("work_mem", "shared_buffers", "temp_buffers", "hash_mem_multiplier",
                "effective_cache_size", "effective_io_concurrency", "maintenance_io_concurrency",
                "io_method", "io_workers", "io_max_concurrency", "io_combine_limit")
WORK_MEM_DEFINE = re.compile(r"^#define SITE_WORK_MEM ([0-9]+)$", re.M)


def checked_work_mem(value):
    if type(value) is not int or value not in WORK_MEM_PROFILES:
        raise ValueError(f"unsupported measured work_mem profile: {value!r} kB")
    return value


def work_mem_setting(value):
    return f"work_mem='{checked_work_mem(value) // 1024}MB'"


def with_work_mem(settings, value):
    if sum(setting.startswith("work_mem=") for setting in settings) != 1:
        raise ValueError("a measured session needs exactly one work_mem setting")
    return tuple(work_mem_setting(value) if setting.startswith("work_mem=") else setting
                 for setting in settings)


def scope_work_mem(directory):
    values = WORK_MEM_DEFINE.findall((directory / "fixture-windows.h").read_text())
    if len(values) != 1:
        raise ValueError("measurement fixture needs one SITE_WORK_MEM definition")
    return checked_work_mem(int(values[0]))


def point_read_spec(spec, value):
    """Change only the configuration description, keeping the frozen method."""
    value = checked_work_mem(value)
    if value == DEFAULT_WORK_MEM_KB:
        return spec
    result = copy.deepcopy(spec)
    setting = result["method"]["settings"]
    if setting.count("work_mem 4 MB") != 1:
        raise ValueError("unexpected point-read reference work_mem")
    result["method"]["settings"] = setting.replace("work_mem 4 MB", f"work_mem {value // 1024} MB")
    return result


def configure_site(directory, requested):
    """Select the profile once, in the new site's copied fixture header."""
    original = scope_work_mem(directory)
    value = checked_work_mem(int(requested)) if requested else original
    if value != original:
        header = directory / "fixture-windows.h"
        header.write_text(WORK_MEM_DEFINE.sub(f"#define SITE_WORK_MEM {value}", header.read_text()))
        for name in ("fit-protocol.txt", "point-reads.json"):
            path = directory / name
            text = path.read_text()
            if text.count("work_mem 4 MB") != 1:
                raise ValueError(f"unexpected reference work_mem in {name}")
            path.write_text(text.replace("work_mem 4 MB", f"work_mem {value // 1024} MB"))
    return value


def measured_work_mem():
    # prepare.sh exports the value of the copied header in its site env.sh.
    return checked_work_mem(int(os.environ.get("PGQI_MEASURED_WORK_MEM_KB", DEFAULT_WORK_MEM_KB)))


def check_configuration(configuration, work_mem_kb, expected=None):
    work_mem_kb = checked_work_mem(work_mem_kb)
    if (not isinstance(configuration, dict) or
            configuration.get("work_mem") != [str(work_mem_kb), "kB"] or
            not set(PROFILE_GUCS[:7]) <= configuration.keys() or
            not configuration.keys() <= set(PROFILE_GUCS) or
            any(not isinstance(value, list) or len(value) != 2 or
                not isinstance(value[0], str) or value[1] is not None and not isinstance(value[1], str)
                for value in configuration.values())):
        raise ValueError("missing or different measured PostgreSQL memory/I/O settings")
    if expected is not None and configuration != expected:
        raise ValueError("actual PostgreSQL memory/I/O settings differ from calibration")
    return configuration


def observe_configuration(wire, work_mem_kb, expected=None):
    # This module is also copied to a standalone measurement directory.
    if __package__:
        from tests.phase7.select_carrier.protocol import data_rows, query
    else:
        from protocol import data_rows, query
    names = ", ".join(f"'{name}'" for name in (*PROFILE_GUCS, "io_max_combine_limit"))
    rows = data_rows(query(wire, f"SELECT name, setting, unit FROM pg_settings WHERE name IN ({names})"))
    configuration = {name.decode(): [value.decode(), unit.decode() if unit is not None else None]
                     for name, value, unit in rows}
    # PostgreSQL 18 applies the smaller of both limits and shows io_combine_limit unchanged. With the cap out of the
    # way the recorded value is the one in effect.
    cap = configuration.pop("io_max_combine_limit", None)
    if cap is not None and int(cap[0]) < int(configuration["io_combine_limit"][0]):
        raise ValueError(f"io_max_combine_limit {cap[0]} is below io_combine_limit {configuration['io_combine_limit'][0]}")
    return check_configuration(configuration, work_mem_kb, expected)


def sample_configuration(rows, work_mem_kb):
    observed = [row.get("postgres_configuration") for row in rows]
    # Earlier evidence did not record these settings and used the original
    # 4 MB fixture. It cannot establish a different work_mem profile.
    if observed and all(value is None for value in observed) and work_mem_kb == DEFAULT_WORK_MEM_KB:
        return None
    if not observed or any(value is None or value != observed[0] for value in observed):
        raise ValueError("sample rows must share the same recorded memory/I/O settings")
    for row in rows:
        if row["form"] == "literal":
            expected = {"kind": "literal"}
        else:
            expected = {"kind": "custom_bind", "generic_plans": 0,
                        "custom_plans": 1 if row["instance"] == "fresh" else 2}
        if row.get("plan_class") != expected:
            raise ValueError("sample lacks the actual planned literal or custom Bind evidence")
    return check_configuration(observed[0], work_mem_kb)


def calibration_work_mem(calibration):
    value = checked_work_mem(calibration.get("work_mem_kb", DEFAULT_WORK_MEM_KB))
    configuration = calibration.get("postgres_configuration")
    if ("work_mem_kb" in calibration) != ("postgres_configuration" in calibration):
        raise ValueError("a fitted memory/I/O profile needs both its scope and effective settings")
    if "work_mem_kb" in calibration or configuration is not None:
        check_configuration(configuration, value)
    return value


def calibration_configuration(calibration):
    calibration_work_mem(calibration)
    return calibration.get("postgres_configuration")


def site_configuration(directory):
    value = scope_work_mem(directory)
    path = directory / "profile-configuration.json"
    if not path.is_file() and value == DEFAULT_WORK_MEM_KB:
        return None  # historical replay, before the effective settings were recorded
    return check_configuration(json.loads(path.read_text()), value)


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
