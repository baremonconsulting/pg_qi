#!/usr/bin/env python3
"""Freeze the pilot's paired read inputs from the retained PQ-62 trace."""

import argparse
import json
import random
from pathlib import Path

from tools.phase7.select_site.measurement_plan import CONFIRMATION_VALUES

from . import contract


SEED = 2026120306
SOURCE = "215fe675c95f5e1cd1826e0968ebd909341860a2"


def trace_inputs(path):
    observed, calibration = [], []
    with path.open() as trace:
        version, *counts = trace.readline().split()
        workers, warmup, measured = map(int, counts)
        if version != "PQ62-TAOBENCH-2":
            raise ValueError(f"unrecognised trace format {version}")
        for request in range(warmup + measured):
            for _ in range(workers):
                kind, length = trace.readline().split()
                if kind not in ("S", "R", "W"):
                    raise ValueError(f"unexpected PQ-62 request type {kind}")
                rows = calibration if request < warmup else observed
                for _ in range(int(length)):
                    table, op, oid, eid, etype, _, _ = trace.readline().split(maxsplit=6)
                    if op == "1":
                        if table == "O":
                            rows.append(("object", int(oid)))
                        elif table == "E":
                            rows.append(("edge", int(oid), int(eid), int(etype)))
                        else:
                            raise ValueError(f"unrecognised table {table}")
        if trace.read().strip():
            raise ValueError("unexpected data at end of trace")
    return calibration, observed


def group(source, ordered_edges, edge_ranks, rng):
    sampled = rng.sample(source, 80)
    for seed in rng.sample([row for row in sampled if row[0] == "edge"], 10):
        rank = edge_ranks[seed[1:]]
        low = ordered_edges[max(0, rank - 5)]
        high = ordered_edges[min(rank + 6, len(ordered_edges) - 1)]
        sampled.append(("range", *low, *high, 10))
    for visit in range(10):
        kind = "analytic_literal" if visit % 2 == 0 else "analytic_bind"
        sampled.append((kind, CONFIRMATION_VALUES[(visit // 2) % 2]))
    rng.shuffle(sampled)
    return sampled


def write_fixture(path, objects, edges):
    with path.open("x") as sql:
        sql.write("""CREATE SCHEMA qib06;
CREATE TABLE qib06.objects (
    id bigint PRIMARY KEY, timestamp bigint, value varchar(150) DEFAULT repeat('o', 128)
);
CREATE TABLE qib06.edges (
    id1 bigint, id2 bigint, type smallint, timestamp bigint,
    value varchar(150) DEFAULT repeat('e', 128), PRIMARY KEY (id1, id2, type)
);
COPY qib06.objects(id, timestamp) FROM STDIN;
""")
        for key in objects:
            sql.write(f"{key}\t{key}\n")
        sql.write("\\.\nCOPY qib06.edges(id1, id2, type, timestamp) FROM STDIN;\n")
        for first, second, kind in edges:
            sql.write(f"{first}\t{second}\t{kind}\t{second}\n")
        sql.write("\\.\nVACUUM (FREEZE, ANALYZE) qib06.objects;\nVACUUM (FREEZE, ANALYZE) qib06.edges;\n")


def freeze(trace, expected, output):
    actual = contract.file_sha256(trace)
    if actual != expected:
        raise ValueError("PQ-62 trace checksum changed")
    calibration, observed = trace_inputs(trace)
    objects = sorted({row[1] for row in observed + calibration if row[0] == "object"})
    edges = sorted({row[1:] for row in observed + calibration if row[0] == "edge"})
    edge_ranks = {edge: rank for rank, edge in enumerate(edges)}
    rng = random.Random(SEED)
    blocks = []
    modes = contract.MODES
    for cell, (clients, cache) in enumerate(contract.CELLS):
        for index in range(contract.BLOCKS_PER_CELL):
            rotation = (index + cell) % len(modes)
            blocks.append({
                "clients": clients, "cache": cache, "index": index,
                "order": modes[rotation:] + modes[:rotation],
                "queries": group(observed, edges, edge_ranks, rng),
            })
    output.mkdir(mode=0o700)
    metadata = {
        "seed": SEED, "trace_sha256": actual, "pq62_revision": SOURCE,
        "sourced_object_reads": sum(row[0] == "object" for row in observed),
        "sourced_edge_reads": sum(row[0] == "edge" for row in observed),
        "object_fixture_keys": len(objects), "edge_fixture_keys": len(edges),
        "per_block": {"trace_point": 80, "derived_pq62_batch_range": 10, "analytic": 10},
        "range_source": "PQ-62 batch_read SQL with bounds from observed edge keys",
        "fixture_scope": "All observed trace keys with deterministic payloads",
        "warmup_and_sql_smoke_are_outside_holdout": True,
        "blocks": blocks,
    }
    (output / "corpus.json").write_text(json.dumps(metadata, indent=2) + "\n")
    write_fixture(output / "oltp.sql", objects, edges)
    with (output / "SHA256SUMS").open("x") as stream:
        for name, checksum in contract.seal(output, ("corpus.json", "oltp.sql")).items():
            stream.write(f"{checksum}  {name}\n")
    print(f"Frozen {len(blocks)} paired blocks from {len(observed)} measured reads")
    print(f"The isolated fixture contains {len(objects)} object keys and {len(edges)} edge keys")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path)
    parser.add_argument("sha256")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    freeze(args.trace, args.sha256, args.output)
