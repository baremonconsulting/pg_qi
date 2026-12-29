"""Paired comparison of the isolated physical plan and the ordinary planner."""

import hashlib
import json
import os
import random
import struct
import sys
from pathlib import Path
from statistics import median
from time import perf_counter_ns

from measurement_plan import (LANES, backend_affinity, calibration_affinity, grouped_cohort,
                              instance_confirmation_plan, instance_plan, measurement_profiles, phase_inputs, sample_profile)
from seal_binding import binding_family, read_binding
from session_load import Background, await_sessions
from protocol import checked, connect, data_rows, message, one_value, query, row_description, send, sql
from grouped_subject import GROUPED_DESCRIPTOR, grouped_select

if len(sys.argv) < 3 or sys.argv[2] not in ("triple", "grouped"):
    sys.exit("measure.py requires the triple or grouped measured family")
family = sys.argv[2]
aggregate = ("count(DISTINCT aa), count(DISTINCT ab), count(DISTINCT ac), count(DISTINCT ad), count(DISTINCT ae), "
             "count(DISTINCT af), count(DISTINCT ag)")
AMOUNT = b"0.99999999999999999999999999999999999999"
SUBJECT = f"SELECT {aggregate}, {AMOUNT.decode()}::numeric AS amount FROM comparison_heap WHERE id >= "


def subject(value):
    if family == "grouped":
        return grouped_select(f"BIGINT '{value}'")
    return SUBJECT + str(value)


def native_plan(wire, value):
    results = query(wire, "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + subject(value))
    report, = data_rows(results)
    assert b'Custom Scan' not in report[0]
    return json.loads(report[0])


def choose_lane(wire, lane):
    query(wire, "SET pg_qi.routing_mode = " + ("qualified" if lane == "adopt" else "off"))


def run(wire, form, lane, value, allow_native=False):
    choose_lane(wire, lane)
    if form == "literal":
        request = sql(subject(value))
    elif family == "grouped":
        inputs = b"\0benchmark\0" + struct.pack("!HHHIqH", 1, 1, 1, 8, value, 0)
        request = (message(b"B", inputs) + message(b"D", b"P\0") +
                   message(b"E", struct.pack("!cI", b"\0", 0)) + message(b"S"))
    else:
        inputs = b"\0benchmark\0" + struct.pack("!HHHHIqI", 2, 1, 0, 2, 8, value, len(AMOUNT)) + AMOUNT + struct.pack("!H", 0)
        request = message(b"B", inputs) + message(b"E", struct.pack("!cI", b"\0", 0)) + message(b"S")
    start = perf_counter_ns()
    wire.write(request)
    wire.flush()
    first = None
    rows = []
    row_payloads = []
    descriptors = []
    command_tag = None
    while True:
        kind, size = struct.unpack("!cI", wire.read(5))
        payload = wire.read(size - 4)
        if kind == b"E":
            raise RuntimeError(payload)
        if kind == b"D":
            if first is None:
                first = perf_counter_ns()
            if family == "grouped":
                row_payloads.append(payload)
            else:
                rows.extend(data_rows([(kind, payload)]))
        if kind == b"T":
            descriptors.append((kind, payload))
        if kind == b"C":
            assert command_tag is None
            command_tag = payload
        if kind == b"Z":
            finish = perf_counter_ns()
            assert payload == b"I"
            break
    assert first is not None
    if family == "grouped":
        descriptor = row_description(descriptors)
        assert descriptor == GROUPED_DESCRIPTOR, descriptor
        row_count = len(row_payloads)
        assert 1 <= row_count <= 65537 and command_tag == f"SELECT {row_count}\0".encode()
        # Seal every ordered DataRow after the timed exchange. In particular,
        # do not retain hundreds of copies of a large grouped text result.
        digest = hashlib.sha256()
        for payload in row_payloads:
            digest.update(message(b"D", payload))
        result = {"row_count": row_count, "rows_sha256": digest.hexdigest(),
                  "sqlstate": "00000", "transaction": "I", "command_tag": command_tag[:-1].decode()}
    else:
        row, = rows
        result = [value.decode() for value in row]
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
    sample = {
        "data_seal": actual_seal,
        "cache_ppm": cache_ppm,
        "input": value,
        "form": form,
        "lane": lane,
        "result": result,
        "first_row_ms": (first - start) / 1e6,
        "completion_ms": (finish - start) / 1e6,
        "witness": witness,
        "stages": stages,
    }
    if family == "grouped":
        sample["family"] = family
        sample["cohort"] = grouped_cohort(value)
        sample["descriptor"] = [[name.decode(), oid, typmod, fmt] for name, oid, typmod, fmt in descriptor]
    return sample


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

phase = sys.argv[3] if len(sys.argv) > 3 else "training"
if phase not in ("training", "validation", "confirmation"):
    sys.exit(f"unknown measurement phase {phase!r}")
confirmation = phase == "confirmation"
values = phase_inputs(family, phase)
if not confirmation:
    if "PGQI_MEASURE_VALUES" in os.environ:
        specified = tuple(int(value) for value in os.environ["PGQI_MEASURE_VALUES"].split(","))
        if family == "grouped" and specified != values:
            sys.exit("measurement inputs differ from the frozen family/phase plan")
        values = specified
    # run-all.sh sets each phase's repeat count and seed (fit-protocol.txt); there is no default.
    for required in ("PGQI_MEASURE_REPEATS", "PGQI_MEASURE_SEED"):
        if required not in os.environ:
            sys.exit(f"{required} is required: run-all.sh sets it for each phase")
    repeats = int(os.environ["PGQI_MEASURE_REPEATS"])
    seed = int(os.environ["PGQI_MEASURE_SEED"])
    if family == "grouped" and (repeats, seed) != {"training": (4, 16497913), "validation": (6, 82401151)}[phase]:
        sys.exit("measurement repeats or seed differ from the frozen phase plan")
    randomizer = random.Random(seed)
settings = (
    "max_parallel_workers_per_gather=0", "enable_presorted_aggregate=off",
    "plan_cache_mode=force_custom_plan", "work_mem='4MB'", "jit=off",
    "default_transaction_read_only=on", "duckdb.force_execution=off",
    # Each lane reports the stages of its run (PQ-84), so the compared latency shows what it contains.
    "pg_qi.measure_select_stages=on"
)
if family == "grouped":
    name = b"benchmark\0" + grouped_select("$1").encode() + b"\0"
    parameter_types = struct.pack("!HI", 1, 20)
else:
    name = b"benchmark\0" + SUBJECT.encode().replace(AMOUNT + b"::numeric", b"$2") + b"$1\0"
    parameter_types = struct.pack("!HII", 2, 20, 1700)

binding = read_binding(directory)
if binding_family(binding) != family:
    raise RuntimeError("measurement family differs from its independently verified seal")
seal_id = binding["binding_sha256"]
with connect(directory / "socket") as wire:
    affinity = backend_affinity(wire)
    if confirmation:
        calibration = json.loads((directory / "calibration.json").read_text())
        if calibration_affinity(calibration) != affinity:
            raise RuntimeError("confirmation backend CPU affinity differs from calibration")
        if calibration.get("data_seal_sha256") != seal_id:
            raise RuntimeError("confirmation data seal differs from calibration")
        if calibration.get("family", "triple") != family:
            raise RuntimeError("confirmation family differs from calibration")
    for setting in settings:
        query(wire, "SET " + setting)
    if one_value(wire, "SHOW qi_select_test.data_seal").decode() != seal_id:
        raise RuntimeError("the expected measured-site seal is unavailable")
    paths = data_rows(query(wire, (directory / "cache-files.sql").read_text()))
    files = [data / name.decode() for (name,) in paths]
    assert files and all(not Path(str(path) + ".1").exists() for path in files)
    reference = {value: native_plan(wire, value) for value in values}
    (directory / "native-witness.json").write_text(json.dumps(reference, indent=2) + "\n")

affinity_set = set(affinity)
plan = instance_confirmation_plan(affinity, family) if confirmation else instance_plan(values, repeats, randomizer, affinity)
for block, (instance, form, sessions, value, lanes) in enumerate(plan):
    measurements = []
    with Background(directory / "socket", settings, subject(BACKGROUND_INPUT), sessions - 1) as load:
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
                parse_ms = None
                if form == "bind":
                    # The Parse of the prepared statement, in the lane's routing mode, timed on its own.
                    choose_lane(wire, lane)
                    start = perf_counter_ns()
                    checked(send(wire, message(b"P", name + parameter_types), message(b"S")), b"I")
                    parse_ms = (perf_counter_ns() - start) / 1e6
                await_sessions(wire, sessions)
                conditioning = condition_instance(wire, instance, form, lane, value)
                sample = run(wire, form, lane, value)
                sample["parse_ms"] = parse_ms
                sample["instance"] = instance
                sample["sessions"] = sessions
                sample["conditioning"] = conditioning
                sample["cpu_affinity"] = list(observed_affinity)
                if lane == "adopt":
                    observed = dict(field.split("=", 1) for field in sample["witness"].split(";"))
                    assert int(observed["workload"].split(",")[CONCURRENT_QUERIES]) == sessions, sample["witness"]
                measurements.append(sample)
    assert all(sample["result"] == measurements[0]["result"] for sample in measurements), measurements
    for sample in measurements:
        sample["block"] = block
    samples.extend(measurements)
    with (directory / "measurement-progress.jsonl").open("a") as progress:
        progress.write(json.dumps(measurements) + "\n")

(directory / "samples.json").write_text(json.dumps(samples, indent=2) + "\n")
for instance, form, sessions, cohort in measurement_profiles(affinity, family):
    for lane in LANES:
        subset = [row for row in samples
                  if sample_profile(row, family) == (instance, form, sessions, cohort) and row["lane"] == lane]
        print(instance, form, f"{sessions}s", cohort or "triple", lane, len(subset),
              f"first-row-ms={median(row['first_row_ms'] for row in subset):.2f}",
              f"completion-ms={median(row['completion_ms'] for row in subset):.2f}", flush=True)
