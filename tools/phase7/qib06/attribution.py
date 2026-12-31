"""PQ-89: attribute the per-read cost of each layer that the pilot loads with pg_qi, on the pilot's short reads.

Each visit is a fresh server on the pilot fixture with a warm cache and one session that replays every short read of
the frozen corpus (point and range reads through the pilot's named prepared statements). The configurations add one
layer at a time: stock PostgreSQL; pg_duckdb loaded; pg_duckdb, the measured site and pg_qi with routing off; the same
with routing shadow; and off and shadow with the pilot's receipt SHOW after each read. A cycle visits every
configuration once, and the order rotates: in every six cycles each configuration takes every position once.
"""

import argparse
import fcntl
import json
import math
import os
import statistics
import struct
from dataclasses import dataclass
from pathlib import Path

from tests.phase7.select_carrier.protocol import checked, connect, message, one_value, query, send

from . import contract, run
from .contract import ANALYTIC
from ..select_site.measurement_plan import calibration_configuration, calibration_work_mem, observe_configuration


@dataclass(frozen=True)
class Configuration:
    name: str
    layers: str
    mode: str | None
    show: bool

    def preload(self, site):
        return {"stock": "", "duckdb": "pg_duckdb", "pg_qi": f"pg_duckdb,{site},pg_qi"}[self.layers]

    def server_mode(self):
        # The pilot's server adds the pg_duckdb settings for every mode but its stock one.
        return "postgresql" if self.layers == "stock" else self.mode or "off"


CONFIGURATIONS = (
    Configuration("stock", "stock", None, False),
    Configuration("duckdb", "duckdb", None, False),
    Configuration("off", "pg_qi", "off", False),
    Configuration("off+show", "pg_qi", "off", True),
    Configuration("shadow", "pg_qi", "shadow", False),
    Configuration("shadow+show", "pg_qi", "shadow", True),
)
# Each layer is compared with the configuration that has everything below it.
LAYERS = (
    ("pg_duckdb loaded", "duckdb", "stock"),
    ("pg_qi and site, off", "off", "duckdb"),
    ("pg_qi shadow over off", "shadow", "off"),
    ("receipt SHOW between reads (off)", "off+show", "off"),
    ("receipt SHOW between reads (shadow)", "shadow+show", "shadow"),
)


def plan(cycles):
    """Rotations of the configurations; only whole sets of rotations give every configuration every position equally."""
    names = [config.name for config in CONFIGURATIONS]
    if cycles <= 0 or cycles % len(names):
        raise ValueError(f"cycles must be a positive multiple of {len(names)}")
    return [names[cycle % len(names):] + names[:cycle % len(names)] for cycle in range(cycles)]


def percentile(values, fraction):
    ordered = sorted(values)
    return ordered[math.ceil(fraction * len(ordered)) - 1]


def describe(values):
    return {"count": len(values), "mean_ns": statistics.fmean(values),
            **{f"p{int(f * 100)}_ns": percentile(values, f) for f in (.5, .9, .95, .99)}}


def summarize(samples, rounds):
    configurations = {}
    for config in CONFIGURATIONS:
        values = samples[config.name]
        entry = describe(values)
        if config.name != "stock":
            stock = describe(samples["stock"])
            entry["vs_stock"] = {f"{key[:-3]}_delta_ns": entry[key] - stock[key] for key in ("p50_ns", "p95_ns", "p99_ns")}
        configurations[config.name] = entry
    layers = {}
    for label, upper, lower in LAYERS:
        pairs = list(zip(rounds[upper], rounds[lower], strict=True))
        layers[label] = {
            "upper": upper, "lower": lower,
            "median_delta_ns": statistics.median(samples[upper]) - statistics.median(samples[lower]),
            "p95_delta_ns": percentile(samples[upper], .95) - percentile(samples[lower], .95),
            "rounds": len(pairs),
            "rounds_higher": sum(statistics.median(a) > statistics.median(b) for a, b in pairs),
            "round_median_deltas_ns": [statistics.median(a) - statistics.median(b) for a, b in pairs],
        }
    return {"configurations": configurations, "layers": layers}


def session(socket, config, requests, calibration):
    completions = []
    results = []
    with connect(socket, timeout=120) as wire:
        for setting in run.session_settings(calibration):
            query(wire, "SET " + setting)
        work_mem_kb = calibration_work_mem(calibration)
        configuration = observe_configuration(wire, work_mem_kb, calibration_configuration(calibration))
        if config.layers != "stock":
            query(wire, "SET duckdb.force_execution=off")
        if config.mode:
            query(wire, "SET pg_qi.routing_mode=" + config.mode)
        for name, (statement, oids) in run.QUERIES.items():
            parameters = struct.pack("!H", len(oids)) + b"".join(struct.pack("!I", oid) for oid in oids)
            parse = name.encode() + b"\0" + statement.encode() + b"\0" + parameters
            checked(send(wire, message(b"P", parse), message(b"S")), b"I")
        for request in requests:
            sample = run.perform(wire, request)
            if sample["sqlstate"] != "00000":
                raise ValueError(f"{config.name}: {request[0]} failed with {sample['sqlstate']}")
            completions.append(sample["completion_ns"])
            results.append({key: sample[key] for key in ("row_count", "types", "rows_sha256", "sqlstate", "transaction")})
            if config.show:
                one_value(wire, "SHOW pg_qi.qualified_evidence")
        pid = int(one_value(wire, "SELECT pg_backend_pid()"))
        identity = run.backend_identity(wire, pid)
        identity["postgres_configuration"] = observe_configuration(wire, work_mem_kb, configuration)
    return completions, identity, contract.object_sha256(results)


def configuration_valid(config, identity, expected_seal):
    if config.layers == "stock":
        return contract.stock_baseline_valid(identity)
    if config.layers == "pg_qi":
        return contract.loaded_mode_valid(identity, config.mode, expected_seal)
    settings = identity["settings"]
    return (settings["shared_preload_libraries"] == "pg_duckdb" and
            settings["session_preload_libraries"] == settings["local_preload_libraries"] == "" and
            settings["duckdb.force_execution"] == "off" and settings["pg_qi.enabled"] is None and
            settings["pg_qi.routing_mode"] is None and settings["qi_select_test.data_seal"] is None)


def measure(pilot, build, site, output, cycles):
    corpus = json.loads((pilot / "frozen/corpus.json").read_text())
    contract.schedule(corpus)
    requests = [request for block in corpus["blocks"] for request in block["queries"] if request[0] not in ANALYTIC]
    files = run.relation_paths(pilot)
    calibration = site.parent / "calibration.json"
    profile = json.loads(calibration.read_text())
    expected_seal = profile.get("data_seal_sha256")
    affinity = sorted(os.sched_getaffinity(0))
    manifest = {
        "purpose": "pq89-layer-attribution",
        "installation": run.installed_identity(build, site, calibration),
        "corpus": contract.file_sha256(pilot / "frozen/corpus.json"),
        "short_reads_per_visit": len(requests),
        "cache": "warm",
        "cycles": cycles,
        "configurations": [config.__dict__ for config in CONFIGURATIONS],
        "postgres_session_settings": list(run.session_settings(profile)),
        "cpu_affinity": affinity,
        "fixture": contract.seal(pilot, (str(path.relative_to(pilot)) for path in [pilot / "relations.tsv", *files])),
        "driver": {path.name: contract.file_sha256(path) for path in sorted(Path(__file__).parent.glob("*.py"))},
    }
    manifest["driver"]["protocol.py"] = contract.file_sha256(Path(run.protocol.__file__))
    output.mkdir(mode=0o700)
    (output / "logs").mkdir(mode=0o700)
    contract.write_json(output / "manifest.json", manifest)
    by_name = {config.name: config for config in CONFIGURATIONS}
    samples = {config.name: [] for config in CONFIGURATIONS}
    rounds = {config.name: [] for config in CONFIGURATIONS}
    reference = None
    with (output / "visits.jsonl").open("x", buffering=1) as stream:
        for cycle, order in enumerate(plan(cycles)):
            for position, name in enumerate(order):
                config = by_name[name]
                log = output / "logs" / f"{cycle:02d}-{name}.log"
                with run.server(pilot, build / "prefix", site, config.server_mode(), 1, log,
                                preload=config.preload(site)) as (socket, _):
                    initial, prepared = run.prepare_cache(files, "warm")
                    completions, identity, result_digest = session(socket, config, requests, profile)
                stream.write(json.dumps({"cycle": cycle, "position": position, "configuration": name,
                                         "cache_initial_ppm": initial, "cache_prepared_ppm": prepared,
                                         "completion_ns": completions, "backend": identity,
                                         "result_sha256": result_digest}) + "\n")
                os.fsync(stream.fileno())
                if (not configuration_valid(config, identity, expected_seal) or identity["cpu_affinity"] != affinity):
                    raise ValueError(f"{name}: actual configuration or CPU affinity differs")
                if reference is None:
                    reference = result_digest
                if result_digest != reference:
                    raise ValueError(f"{name}: result identity differs from the frozen short-read sequence")
                samples[name].extend(completions)
                rounds[name].append(completions)
                print(cycle, name, f"median={statistics.median(completions) / 1e3:.1f}us", flush=True)
    result = {"manifest_sha256": contract.file_sha256(output / "manifest.json"), **summarize(samples, rounds)}
    contract.write_json(output / "attribution.json", result)
    contract.write_json(output / "samples.json", rounds)
    for label, layer in result["layers"].items():
        print(f"{label}: median {layer['median_delta_ns'] / 1e3:+.2f}us, p95 {layer['p95_delta_ns'] / 1e3:+.2f}us, "
              f"higher in {layer['rounds_higher']}/{layer['rounds']} cycles", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("pilot", "build", "site", "output"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--cycles", type=int, default=12)
    args = parser.parse_args()
    plan(args.cycles)
    pilot = args.pilot.resolve()
    with (pilot / "run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        measure(pilot, args.build.resolve(), args.site.resolve(), args.output.resolve(), args.cycles)


if __name__ == "__main__":
    main()
