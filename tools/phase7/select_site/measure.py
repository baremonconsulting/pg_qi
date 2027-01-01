"""Paired comparison of the isolated physical plan and the ordinary planner."""

import json
import os
import random
import struct
import sys
from pathlib import Path
from statistics import median
from time import perf_counter_ns

from measurement_plan import (CONFIRMATION_VALUES, LANES, backend_affinity, calibration_affinity,
                              calibration_configuration, calibration_work_mem, instance_confirmation_plan,
                              instance_plan, measurement_groups, observe_configuration, scope_work_mem,
                              site_configuration, with_work_mem)
from seal_binding import read_binding
from session_load import Background, await_sessions
from protocol import checked, connect, data_rows, message, one_value, query, send, sql

if len(sys.argv) < 3 or sys.argv[2] != "triple":
    sys.exit("measure.py measures only the triple aggregate over comparison_heap, as run.sh asks")
aggregate = ("count(DISTINCT aa), count(DISTINCT ab), count(DISTINCT ac), count(DISTINCT ad), count(DISTINCT ae), "
             "count(DISTINCT af), count(DISTINCT ag)")
AMOUNT = b"0.99999999999999999999999999999999999999"
SUBJECT = f"SELECT {aggregate}, {AMOUNT.decode()}::numeric AS amount FROM comparison_heap WHERE id >= "


def native_plan(wire, value):
    results = query(wire, "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + SUBJECT + str(value))
    report, = data_rows(results)
    assert b'Custom Scan' not in report[0]
    return json.loads(report[0])


def choose_lane(wire, lane):
    query(wire, "SET pg_qi.routing_mode = " + ("qualified" if lane == "adopt" else "off"))


def run(wire, form, lane, value, allow_native=False):
    choose_lane(wire, lane)
    if form == "literal":
        request = sql(SUBJECT + str(value))
    else:
        inputs = b"\0benchmark\0" + struct.pack("!HHHHIqI", 2, 1, 0, 2, 8, value, len(AMOUNT)) + AMOUNT + struct.pack("!H", 0)
        request = message(b"B", inputs) + message(b"E", struct.pack("!cI", b"\0", 0)) + message(b"S")
    start = perf_counter_ns()
    wire.write(request)
    wire.flush()
    first = None
    rows = None
    while True:
        kind, size = struct.unpack("!cI", wire.read(5))
        payload = wire.read(size - 4)
        if kind == b"E":
            raise RuntimeError(payload)
        if kind == b"D":
            first = perf_counter_ns()
            rows, = data_rows([(kind, payload)])
        if kind == b"Z":
            finish = perf_counter_ns()
            assert payload == b"I"
            break
    assert rows is not None
    # The stage report of this run, read before any other statement replaces it.
    stages = one_value(wire, "SHOW pg_qi.select_stage_timings").decode()
    cache_ppm = None
    witness = "PostgreSQL with routing disabled"
    if lane == "adopt":
        witness = one_value(wire, "SHOW pg_qi.qualified_evidence").decode()
        if not (allow_native and "engine=postgresql" in witness):
            assert "engine=duckdb;eligible=pass;safe=pass;beneficial=pass;provider_scans=1" in witness, witness
            assert ";workload=" in witness, witness
            cache_ppm = int(one_value(wire, "SHOW qi_select_test.cache_ppm"))
            assert cache_ppm >= 900000, cache_ppm
    actual_seal = one_value(wire, "SHOW qi_select_test.data_seal").decode()
    if actual_seal != seal_id:
        raise RuntimeError("the measured-site seal became unavailable or changed")
    return {
        "data_seal": actual_seal,
        "cache_ppm": cache_ppm,
        "input": value,
        "form": form,
        "lane": lane,
        "result": [value.decode() for value in rows],
        "first_row_ms": (first - start) / 1e6,
        "completion_ms": (finish - start) / 1e6,
        "witness": witness,
        "stages": stages,
    }


def condition_instance(wire, instance, form, lane, value):
    if instance == "fresh":
        return None
    if instance == "reused":
        return run(wire, form, lane, value)["witness"]
    # A different budget creates a private instance before the primary scope is restored.
    budget = int(one_value(wire, "SHOW duckdb.max_memory").removesuffix(b"MB"))
    assert budget > 1
    query(wire, f"SET duckdb.max_memory = {budget - 1}")
    staged = run(wire, form, lane, value, allow_native=True)
    query(wire, f"SET duckdb.max_memory = {budget}")
    return staged["witness"]


# Position of the concurrency axis in a receipt's workload, as in QiBenefitWorkloadAxis.
CONCURRENT_QUERIES = 9
# The native analytic read that the other sessions of a multi-session block run in a loop.
BACKGROUND_INPUT = 190001


directory = Path(sys.argv[1])
data = Path(os.environ["PGQI_BENCH_DATA"])
samples = []
page_buffer = bytearray(4 * 1024 * 1024)

confirmation = len(sys.argv) > 3 and sys.argv[3] == "confirmation"
if confirmation:
    values = CONFIRMATION_VALUES
else:
    # Training and validation share these thresholds.
    values = tuple(int(value) for value in os.getenv("PGQI_MEASURE_VALUES", "190001,580001,840001").split(","))
    # run-all.sh sets each phase's repeat count and seed (fit-protocol.txt); there is no default.
    for required in ("PGQI_MEASURE_REPEATS", "PGQI_MEASURE_SEED"):
        if required not in os.environ:
            sys.exit(f"{required} is required: run-all.sh sets it for each phase")
    repeats = int(os.environ["PGQI_MEASURE_REPEATS"])
    randomizer = random.Random(int(os.environ["PGQI_MEASURE_SEED"]))
work_mem_kb = scope_work_mem(directory)
configuration = site_configuration(directory)
if configuration is None:
    raise ValueError("a new measurement needs the prepared memory/I/O configuration")
settings = with_work_mem((
    "max_parallel_workers_per_gather=0", "enable_presorted_aggregate=off",
    "plan_cache_mode=force_custom_plan", "work_mem='4MB'", "jit=off",
    "default_transaction_read_only=on", "duckdb.force_execution=off",
    # Each lane reports the stages of its run (PQ-84), so the compared latency shows what it contains.
    "pg_qi.measure_select_stages=on"
), work_mem_kb)
name = b"benchmark\0" + SUBJECT.encode().replace(AMOUNT + b"::numeric", b"$2") + b"$1\0"

seal_id = read_binding(directory)["binding_sha256"]
with connect(directory / "socket") as wire:
    affinity = backend_affinity(wire)
    if confirmation:
        calibration = json.loads((directory / "calibration.json").read_text())
        if calibration_affinity(calibration) != affinity:
            raise RuntimeError("confirmation backend CPU affinity differs from calibration")
        if calibration.get("data_seal_sha256") != seal_id:
            raise RuntimeError("confirmation data seal differs from calibration")
        if calibration_work_mem(calibration) != work_mem_kb or calibration_configuration(calibration) != configuration:
            raise RuntimeError("confirmation settings differ from calibration")
    for setting in settings:
        query(wire, "SET " + setting)
    observe_configuration(wire, work_mem_kb, configuration)
    if one_value(wire, "SHOW qi_select_test.data_seal").decode() != seal_id:
        raise RuntimeError("the expected measured-site seal is unavailable")
    paths = data_rows(query(wire, (directory / "cache-files.sql").read_text()))
    files = [data / name.decode() for (name,) in paths]
    assert files and all(not Path(str(path) + ".1").exists() for path in files)
    reference = {value: native_plan(wire, value) for value in values}
    (directory / "native-witness.json").write_text(json.dumps(reference, indent=2) + "\n")

affinity_set = set(affinity)
plan = instance_confirmation_plan(affinity) if confirmation else instance_plan(values, repeats, randomizer, affinity)
for block, (instance, form, sessions, value, lanes) in enumerate(plan):
    measurements = []
    with Background(directory / "socket", settings, SUBJECT + str(BACKGROUND_INPUT), sessions - 1) as load:
        if any(os.sched_getaffinity(pid) != affinity_set for pid in load.pids):
            raise RuntimeError("background PostgreSQL backend CPU affinity differs from the measurement plan")
        for lane in lanes:
            # Hold the OS cache cohort constant while initialising a fresh backend.
            for path in files:
                with path.open("rb", buffering=0) as source:
                    while source.readinto(page_buffer):
                        pass
            with connect(directory / "socket") as wire:
                observed_affinity = backend_affinity(wire)
                if observed_affinity != affinity:
                    raise RuntimeError("measured PostgreSQL backend CPU affinity differs from the measurement plan")
                for setting in settings:
                    query(wire, "SET " + setting)
                observed_configuration = observe_configuration(wire, work_mem_kb, configuration)
                parse_ms = None
                if form == "bind":
                    # The Parse of the prepared statement, in the lane's routing mode, timed on its own.
                    choose_lane(wire, lane)
                    start = perf_counter_ns()
                    checked(send(wire, message(b"P", name + struct.pack("!HII", 2, 20, 1700)), message(b"S")), b"I")
                    parse_ms = (perf_counter_ns() - start) / 1e6
                await_sessions(wire, sessions)
                conditioning = condition_instance(wire, instance, form, lane, value)
                sample = run(wire, form, lane, value)
                observe_configuration(wire, work_mem_kb, observed_configuration)
                sample["postgres_configuration"] = observed_configuration
                if form == "bind":
                    generic, custom = data_rows(query(wire, "SELECT generic_plans, custom_plans FROM "
                                                        "pg_prepared_statements WHERE name='benchmark'"))[0]
                    expected = 1 if instance == "fresh" else 2
                    if (int(generic), int(custom)) != (0, expected):
                        raise ValueError("measured Bind did not execute the planned custom preparation")
                    sample["plan_class"] = {"kind": "custom_bind", "generic_plans": int(generic),
                                            "custom_plans": int(custom)}
                else:
                    sample["plan_class"] = {"kind": "literal"}
                sample["parse_ms"] = parse_ms
                sample["instance"] = instance
                sample["sessions"] = sessions
                sample["conditioning"] = conditioning
                sample["cpu_affinity"] = list(observed_affinity)
                if lane == "adopt":
                    observed = dict(field.split("=", 1) for field in sample["witness"].split(";"))
                    assert int(observed["workload"].split(",")[CONCURRENT_QUERIES]) == sessions, sample["witness"]
                measurements.append(sample)
    assert len({tuple(sample["result"]) for sample in measurements}) == 1, measurements
    for sample in measurements:
        sample["block"] = block
    samples.extend(measurements)
    with (directory / "measurement-progress.jsonl").open("a") as progress:
        progress.write(json.dumps(measurements) + "\n")

(directory / "samples.json").write_text(json.dumps(samples, indent=2) + "\n")
for instance, form, sessions in measurement_groups(affinity):
    for lane in LANES:
        subset = [row for row in samples
                  if (row["instance"], row["form"], row["sessions"], row["lane"]) == (instance, form, sessions, lane)]
        print(instance, form, f"{sessions}s", lane, len(subset),
              f"first-row-ms={median(row['first_row_ms'] for row in subset):.2f}",
              f"completion-ms={median(row['completion_ms'] for row in subset):.2f}", flush=True)
