"""Incremental point-read overhead within the loaded stack, checked against point-reads.json."""

import gzip
import hashlib
import itertools
import json
import random
import struct
import sys
from pathlib import Path
from statistics import median, quantiles
from time import perf_counter_ns

from protocol import checked, connect, data_rows, message, one_value, query, send, sql
from measurement_plan import calibration_configuration, calibration_work_mem, observe_configuration, with_work_mem

directory = Path(sys.argv[1])
socket_directory = Path(sys.argv[2])
spec_text = (directory / "point-reads.json").read_bytes()
spec = json.loads(spec_text)
assert spec["comparison"] == {"scope": "incremental_loaded_stack", "baseline_lane": "loaded_off"}
limits = spec["limits"]
method = spec["method"]
calibration = json.loads((directory / "calibration.json").read_text())
work_mem_kb = calibration_work_mem(calibration)
configuration = calibration_configuration(calibration)
SETTINGS = with_work_mem((
    "max_parallel_workers_per_gather=0", "work_mem='4MB'", "jit=off", "default_transaction_read_only=on",
    "plan_cache_mode=force_custom_plan", "duckdb.force_execution=off",
), work_mem_kb)
# Each lane's settings, applied in this order. Routing is switched off before pg_qi is disabled or enabled.
LANES = {
    "loaded_off": ("pg_qi.routing_mode=off", "pg_qi.enabled=off"),
    "observing": ("pg_qi.routing_mode=off", "pg_qi.enabled=on"),
    "routed": ("pg_qi.enabled=on", "pg_qi.routing_mode=qualified"),
}
ORDERS = list(itertools.permutations(LANES))
# The statement, the type OIDs of its parameters and the keys it reads.
QUERIES = {
    "obj_get": ("SELECT id, otype, version, data FROM tao_objects WHERE id = $1", (20,),
                lambda rng: (rng.randint(1, 1000000),)),
    "assoc_range": ("SELECT id2, atime, data FROM tao_assocs WHERE id1 = $1 AND atype = $2 ORDER BY atime DESC LIMIT 10",
                    (20, 23), lambda rng: (rng.randint(1, 250000), rng.randint(1, 4))),
    "assoc_count": ("SELECT count(*) FROM tao_assocs WHERE id1 = $1 AND atype = $2", (20, 23),
                    lambda rng: (rng.randint(1, 250000), rng.randint(1, 4))),
}
PACK = {20: "!q", 23: "!i"}
assert method["blocks"] % len(ORDERS) == 0, method


def literal(statement, key):
    for position, value in reversed(list(enumerate(key, start=1))):
        statement = statement.replace(f"${position}", str(value))
    return statement


def bind(types, key):
    values = b"".join(struct.pack("!I", struct.calcsize(PACK[oid])) + struct.pack(PACK[oid], value)
                      for oid, value in zip(types, key))
    body = b"\0point\0" + struct.pack("!HH", 1, 1) + struct.pack("!H", len(key)) + values + struct.pack("!H", 0)
    return message(b"B", body) + message(b"E", b"\0" + struct.pack("!I", 0)) + message(b"S")


def read(wire, request):
    start = perf_counter_ns()
    replies = checked(send(wire, request), b"I")
    return (perf_counter_ns() - start) / 1000, data_rows(replies)


def statistics(samples):
    return {"median_us": median(samples), "p99_us": quantiles(samples, n=100)[98], "reads": len(samples)}


def overhead(blocks, lanes, lane, baseline):
    """The block is the unit of pairing: latency regimes that last several blocks affect every lane in a block alike."""
    differences = [block[lane] - block[baseline] for block in blocks]
    reference = median(block[baseline] for block in blocks)
    return {
        "median_us": median(differences),
        "median_ratio": median(differences) / reference,
        "p99_us": lanes[lane]["p99_us"] - lanes[baseline]["p99_us"],
        "pooled_median_us": lanes[lane]["median_us"] - lanes[baseline]["median_us"],
        "pooled_median_ratio": (lanes[lane]["median_us"] - lanes[baseline]["median_us"]) / lanes[baseline]["median_us"],
    }


rng = random.Random(20261130)
report = {"limits": limits, "spec_sha256": hashlib.sha256(spec_text).hexdigest(), "runs": method["runs"],
          "comparison": spec["comparison"], "results": {}, "violations": []}
if configuration is not None:
    report["postgres_configuration"] = configuration
samples = gzip.open(directory / "point-read-samples.csv.gz", "wt", compresslevel=6)
samples.write("run,cell,block,position,lane,read,key,latency_us\n")
for kind, (statement, types, keys) in QUERIES.items():
    for protocol in ("simple", "bind"):
        name = f"{kind}/{protocol}"
        runs = []
        decisions = {}
        for run in range(method["runs"]):
            sequence = [keys(rng) for _ in range(method["blocks"] * method["reads_per_block"])]
            latency = {lane: [] for lane in LANES}
            rows = {lane: [] for lane in LANES}
            blocks = []
            # One backend runs all lanes, so their settings are the only difference between them.
            with connect(socket_directory) as wire:
                for setting in SETTINGS:
                    query(wire, "SET " + setting)
                observe_configuration(wire, work_mem_kb, configuration)
                if protocol == "bind":
                    parse = message(b"P", b"point\0" + statement.encode() + b"\0" + struct.pack("!H", len(types)) +
                                    b"".join(struct.pack("!I", oid) for oid in types))
                    checked(send(wire, parse, message(b"S")), b"I")
                # The tables are read once before the first timed read.
                for setting in LANES["loaded_off"]:
                    query(wire, "SET " + setting)
                for table in ("tao_objects", "tao_assocs"):
                    query(wire, f"SELECT count(*) FROM {table}")
                for block in range(method["blocks"]):
                    chunk = sequence[block * method["reads_per_block"]:(block + 1) * method["reads_per_block"]]
                    blocks.append({})
                    # The block's keys are read once, untimed, so that no lane pays for the block's cold pages.
                    for setting in LANES["loaded_off"]:
                        query(wire, "SET " + setting)
                    for key in chunk:
                        read(wire, sql(literal(statement, key)) if protocol == "simple" else bind(types, key))
                    for position, lane in enumerate(ORDERS[block % len(ORDERS)]):
                        before = len(latency[lane])
                        for setting in LANES[lane]:
                            query(wire, "SET " + setting)
                        for index, key in enumerate(chunk):
                            request = sql(literal(statement, key)) if protocol == "simple" else bind(types, key)
                            elapsed, result = read(wire, request)
                            latency[lane].append(elapsed)
                            rows[lane].append(result)
                            samples.write(f"{run},{name},{block},{position},{lane},{index},"
                                          f"{':'.join(map(str, key))},{elapsed:.3f}\n")
                            # Outside the timed interval, in every lane alike.
                            receipt = one_value(wire, "SHOW pg_qi.qualified_evidence").decode()
                            if lane == "routed":
                                facts = dict(field.split("=", 1) for field in receipt.split(";") if "=" in field)
                                outcome = (facts.get("engine"), facts.get("reason"), facts.get("proposals"))
                                engine, reason, proposals = outcome
                                if engine not in ("postgresql", "duckdb") or not reason:
                                    raise ValueError(f"missing point-read engine attribution: {receipt}")
                                if engine == "postgresql" and not receipt.startswith("not_observed;"):
                                    if facts.get("provider_scans") != "0" or proposals is None:
                                        raise ValueError(f"missing native point-read refusal evidence: {receipt}")
                                decisions[outcome] = decisions.get(outcome, 0) + 1
                        blocks[-1][lane] = median(latency[lane][before:])
                observe_configuration(wire, work_mem_kb, configuration)
                if protocol == "bind":
                    generic, custom = data_rows(query(wire, "SELECT generic_plans, custom_plans FROM "
                                                        "pg_prepared_statements WHERE name='point'"))[0]
                    expected = len(sequence) * (1 + len(LANES))
                    if (int(generic), int(custom)) != (0, expected):
                        raise ValueError(f"point-read Bind did not execute all {expected} custom plans")
                    plan_class = {"kind": "custom_bind", "generic_plans": int(generic), "custom_plans": int(custom)}
                else:
                    plan_class = {"kind": "literal"}
            assert rows["loaded_off"] == rows["observing"] == rows["routed"], (name, run)
            stats = {lane: statistics(latency[lane]) for lane in LANES}
            runs.append({"lanes": stats, "block_medians_us": blocks,
                         "overhead": overhead(blocks, stats, "routed", "loaded_off"),
                         "overhead_over_observing": overhead(blocks, stats, "routed", "observing"),
                         "observing_over_loaded_off": overhead(blocks, stats, "observing", "loaded_off")})
            if configuration is not None:
                runs[-1]["plan_class"] = plan_class
        aggregate = {
            comparison: {statistic: median(run[comparison][statistic] for run in runs)
                         for statistic in ("median_us", "median_ratio", "p99_us", "pooled_median_us",
                                           "pooled_median_ratio")}
            for comparison in ("overhead", "overhead_over_observing", "observing_over_loaded_off")
        }
        delegated = sum(count for (engine, _, _), count in decisions.items() if engine == "duckdb")
        report["results"][name] = {
            "runs": runs, "median_of_runs": aggregate, "delegated_reads": delegated,
            "decisions": {f"engine={e};reason={r};proposals={p}": c for (e, r, p), c in sorted(decisions.items())},
        }
        checked_overhead = aggregate["overhead"]
        for limit, value in (("median_overhead_us", checked_overhead["median_us"]),
                             ("median_overhead_ratio", checked_overhead["median_ratio"]),
                             ("p99_overhead_us", checked_overhead["p99_us"]), ("delegated_reads", delegated)):
            if value > limits[limit]:
                report["violations"].append(f"{name} {limit}={value:.3f} > {limits[limit]}")
        lanes = " ".join(f"{lane} " + "/".join(f"{run['lanes'][lane]['median_us']:.1f}" for run in runs)
                         for lane in LANES)
        print(f"{name}: medians per run (us) {lanes}; incremental overhead over loaded_off {checked_overhead['median_us']:.1f} us "
              f"({checked_overhead['median_ratio'] * 100:.1f}%; pooled {checked_overhead['pooled_median_us']:.1f} us, "
              f"{checked_overhead['pooled_median_ratio'] * 100:.1f}%), p99 {checked_overhead['p99_us']:.1f} us; over "
              f"observing {aggregate['overhead_over_observing']['median_us']:.1f} us; observing over loaded_off "
              f"{aggregate['observing_over_loaded_off']['median_us']:.1f} us; decisions {report['results'][name]['decisions']}",
              flush=True)
samples.close()

report["passed"] = not report["violations"]
(directory / "point-reads-report.json").write_text(json.dumps(report, indent=2) + "\n")
print("PASS" if report["passed"] else "FAIL: " + "; ".join(report["violations"]))
sys.exit(0 if report["passed"] else 1)
