# Copyright 2026 Baremon s.r.o.
# SPDX-License-Identifier: Apache-2.0
"""Validate TAOBench comparison receipts and summarize measured requests."""

import csv
import math
import random
import re
import statistics
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.phase7.decision_snapshot import parse_v3
from tools.phase7.qib06.report import receipt_fields
from tools.phase7.qib06.run import prepare_cache, resident


MODES = ("postgresql", "off", "shadow", "qualified")
ARMS = tuple(f"{mode}-{form}" for mode in MODES for form in ("prepared", "literal"))
ROUTING_COLUMNS = 10


def require(condition, message):
    if not condition:
        raise ValueError(message)


def make_probe(path):
    # Worker 0 uses standalone operations. Worker 1 uses explicit transactions.
    # Both start with existing NULL-valued rows and end with two missing keys.
    operations = ['O 1 -42 0 0 0 ""', 'E 1 -42 -43 2 0 ""'] * 12
    operations.extend(['O 1 -9223372036854775808 0 0 0 ""',
                       'E 1 -9223372036854775808 -43 2 0 ""'])
    with path.open("w") as out:
        print("PQ62-TAOBENCH-2 2 0 26", file=out)
        for operation in operations:
            for kind in ("S", "R"):
                print(f"{kind} 1\n{operation}", file=out)


def get_audits(directory):
    for path in sorted(directory.glob("read-audit-*.tsv")):
        with path.open() as src:
            yield path.name, [row for row in csv.reader(src, delimiter="\t", quoting=csv.QUOTE_NONE)]


def result_rows(directory):
    return [(name, [row[:2] + row[ROUTING_COLUMNS:] for row in rows])
            for name, rows in get_audits(directory)]


def stage_record(raw):
    values = receipt_fields(raw)
    require(values.get("version") == "1" and values.get("sqlstate") == "00000",
            "read has no current successful stage record")
    run = int(values["run"])
    sequence = int(values["receipt_sequence"])
    require(run > 0 and sequence >= 0, "invalid stage identity")
    return run, sequence


def route_decision(mode, row):
    _, _, old_snapshot, old_receipt, old_stage, old_plan, new_snapshot, new_receipt, new_stage, new_plan = row[:ROUTING_COLUMNS]
    if mode == "postgresql":
        require(all(field == "-" for field in row[2:ROUTING_COLUMNS]), "stock arm has pg_qi instrumentation")
        return ("stock", "none", "postgresql", "stock", 0)
    before, after = parse_v3(old_snapshot), parse_v3(new_snapshot)
    require(all(before[key] == after[key] for key in ("cid", "g")), "snapshot identity changed during read")
    run, sequence = stage_record(new_stage)
    if old_stage != "none":
        require(run == stage_record(old_stage)[0] + 1, "stage record is not from this execution")
    change = int(after["e"]) - int(before["e"])
    plan_change = int(new_plan) - int(old_plan)
    require(change in {0, 1} and plan_change in {0, 1}, "unexpected client planning count")
    event = "planned" if change or plan_change else "no_new_plan"
    if change:
        require(after["s"] == "complete" and after["mode"] == mode, "invalid fresh V3 snapshot")
    if mode in {"off", "shadow"}:
        require(old_receipt == new_receipt == "none" and sequence == 0, "unexpected execution receipt")
        if change:
            require(after["engine"] != "duckdb" and after["request_applied"] == "off", "shadow execution changed engine")
        return (event, after.get("observation", "none") if change else "none", "postgresql", "routing_inactive", 0)

    returned = receipt_fields(new_receipt)
    engine, reason = returned.get("engine"), returned.get("reason")
    if engine == "duckdb":
        require(sequence > 0 and int(returned["sequence"]) == sequence and old_receipt != new_receipt
                and returned.get("provider") == "pg_duckdb" and returned.get("reason") == "selected"
                and all(returned.get(gate) == "pass" for gate in ("eligible", "safe", "beneficial"))
                and int(returned["provider_scans"]) > 0, "DuckDB selection lacks matching V1 execution evidence")
        return (event, "verified", engine, reason, int(returned["provider_scans"]))
    require(engine == "postgresql" and bool(reason), "qualified read has unverified execution evidence")
    if "sequence" in returned:
        require(sequence > 0 and int(returned["sequence"]) == sequence and old_receipt != new_receipt
                and int(returned["provider_scans"]) == 0, "native decision has stale or incompatible V1 evidence")
    else:
        require(sequence == 0 and new_receipt.startswith("not_observed;"), "unknown V1 receipt form")
    return (event, "v1", engine, reason, 0)


def audit_routes(directory, arm, check_prepares=False):
    mode, form = arm.split("-")
    with (directory / "plan-cache.tsv").open() as src:
        cache = {(int(row["worker"]), row["name"]): row for row in csv.DictReader(src, delimiter="\t")}
    for worker, (_, rows) in enumerate(get_audits(directory)):
        generic_events = Counter()
        for index, row in enumerate(rows, 1):
            route = route_decision(mode, row)
            require(route[2] == "postgresql", f"unexpected OLTP delegation in {arm} worker {worker} read {index}")
            if route[0] == "no_new_plan":
                require(form == "prepared", "literal read retained a stale observation")
                generic_events[row[0]] += 1
            yield (worker, index, row[0], row[1], *route)
        if check_prepares:
            for table, name in (("objects", "read_object"), ("edges", "read_edge")):
                plan = cache[worker, name]
                custom, generic = (int(plan[key]) for key in ("custom_plans", "generic_plans"))
                require(custom + generic == (13 if form == "prepared" else 0), "named reads differ from submitted reads")
                if mode != "postgresql":
                    require(generic_events[table] == max(0, generic - 1), "cached generic reads differ from plan counters")


def diagnostics(directory):
    baseline = result_rows(directory / ARMS[0])
    require(len(baseline) == 2 and all(len(rows) == 26 for _, rows in baseline),
            "diagnostics must exercise all reads in both sessions")
    for _, rows in baseline:
        require(all(row[2:] == ["1", "20", "1043", "X3137", "N"] for row in rows[:24]),
                "expected stored timestamp and SQL NULL with bigint/varchar OIDs")
        require(all(row[2:] == ["0", "20", "1043"] for row in rows[24:]),
                "expected missing object and edge with preserved metadata")

    cells = Counter()
    with (directory / "routing.tsv").open("w") as out:
        print("arm\tworker\tread_index\ttable\tscope\tplanning\tobservation\tengine\treason\tprovider_scans", file=out)
        for arm in ARMS:
            arm_dir = directory / arm
            require(result_rows(arm_dir) == baseline, f"diagnostic row parity failed for {arm}")
            with (arm_dir / "statuses.tsv").open() as src:
                statuses = [line.split("\t")[-1].strip() for line in src]
            require(statuses == ["ok"] * 24 + ["not_found"] * 2 + ["ok"] * 26,
                    f"diagnostic misses not handled in {arm}")
            for worker, index, table, scope, *route in audit_routes(arm_dir, arm, check_prepares=True):
                print(arm, worker, index, table, scope, *route, sep="\t", file=out)
                cells[(arm, table, scope, *route)] += 1
    with (directory / "matrix.tsv").open("w") as out:
        print("arm\ttable\tscope\tplanning\tobservation\tengine\treason\tprovider_scans\tcount", file=out)
        for cell, count in sorted(cells.items()):
            print(*cell, count, sep="\t", file=out)


def typed_results(directory):
    expected = {
        "timezone": "UTC", "datestyle": "ISO, YMD", "intervalstyle": "postgres",
        "lc_monetary": "C", "extra_float_digits": "3", "bytea_output": "hex",
        "standard_conforming_strings": "on",
    }
    outcomes = {}
    limits = {}
    for mode in MODES:
        path = directory / f"types-{mode}.tsv"
        with path.with_suffix(".tsv.settings").open() as src:
            settings = dict(csv.reader(src, delimiter="\t"))
        allowed = expected if mode == "postgresql" else {**expected, "pg_qi.routing_mode": mode, "duckdb.force_execution": "off"}
        require({key.lower(): value for key, value in settings.items()} == allowed, f"unexpected type GUCs in {mode}")
        types = set()
        cases = []
        counts = Counter()
        with path.open() as src:
            for row in csv.DictReader(src, delimiter="\t", quoting=csv.QUOTE_NONE):
                require(None not in row and all(value is not None for value in row.values()),
                        f"invalid typed receipt width in {mode}")
                temporary = row["type"].startswith('"pg_temp_')
                if temporary:
                    row["type"] = '"pg_temp".' + row["type"].partition(".")[2]
                    declared = row["declared_oid"]
                    for field in ("result_oid", "parameter_oid"):
                        if row[field] == declared:
                            row[field] = "declared"
                    row["declared_oid"] = "temporary"
                types.add(row["type"])
                counts[row["case"], row["status"]] += 1
                cases.append(tuple((key, value or "") for key, value in row.items()))
        require(bool(types), f"empty type inventory in {mode}")
        outcomes[mode] = sorted(cases)
        limits[mode] = (len(types), counts)
    require(all(result == outcomes["postgresql"] for result in outcomes.values()), "type evidence differs from stock PostgreSQL")
    with (directory / "types-summary.tsv").open("w") as out:
        print("mode\tcase\tstatus\tcount", file=out)
        for mode, (types, counts) in limits.items():
            print(f"{mode}\tinventory\tlisted\t{types}", file=out)
            for (case, status), count in sorted(counts.items()):
                print(f"{mode}\t{case}\t{status}\t{count}", file=out)


def timings_interval(samples, prng):
    point = statistics.median(samples)
    if len(samples) < 2:
        return (point, "na", "na")
    draws = sorted(statistics.median(prng.choices(samples, k=len(samples))) for _ in range(5000))
    return (point, draws[124], draws[4874])


def workload_spill(directory, arm):
    fields = ("database-stats-before.tsv", "database-stats.tsv")
    before, after = [tuple(map(int, (directory / name).read_text().strip().split("|")[-2:])) for name in fields]
    spill = tuple(finish - start for start, finish in zip(before, after, strict=True))
    log_entry = re.compile(r" taobench-" + re.escape(arm) + r" \S+ LOG:.*temporary file: .*size (\d+)$")
    sizes = [int(match[1]) for line in (directory / "server.log").read_text().splitlines()
             if (match := log_entry.search(line))]
    require(spill == (len(sizes), sum(sizes)), f"workload spill is not attributable to {arm} in {directory}")
    return spill


def paired_deltas(directory, metrics):
    prng = random.Random(580352)
    with (directory / "paired-deltas.tsv").open("w") as out:
        print("arm\tmetric\tpairs\tmedian_delta\tlow_95\thigh_95\tmedian_relative_pct\tlow_pct_95\thigh_pct_95", file=out)
        for arm, rows in metrics.items():
            mode, form = arm.split("-")
            if mode == "postgresql":
                continue
            native = metrics[f"postgresql-{form}"]
            for key in ("ok_per_second", "p50_us", "p95_us", "p99_us"):
                observed = [float(row[key]) for row in rows]
                controls = [float(row[key]) for row in native]
                require(all(math.isfinite(value) and value > 0 for value in observed + controls), "invalid paired metric")
                delta = [test - control for test, control in zip(observed, controls, strict=True)]
                relative = [100 * diff / control for diff, control in zip(delta, controls, strict=True)]
                print(arm, key, len(delta), *timings_interval(delta, prng),
                      *timings_interval(relative, prng), sep="\t", file=out)


def audited_replay(directory, trace_digest, requests):
    baseline = None
    counts = Counter()
    for arm in ARMS:
        arm_dir = directory / arm
        require((arm_dir / "input.sha256").read_bytes() == trace_digest, f"wrong correctness trace in {arm}")
        statuses = (arm_dir / "statuses.tsv").read_bytes().splitlines()
        require(len(statuses) == requests, f"missing serial outcomes in {arm}")
        require(all(row.split(b"\t")[-1] in (b"ok", b"not_found") for row in statuses),
                f"serial adapter error in {arm}")
        rows = result_rows(arm_dir)
        require(bool(rows) and sum(len(results) for _, results in rows) > 0, f"no audited read results in {arm}")
        outcome = statuses, rows, (arm_dir / "final-content.sha256").read_bytes()
        if baseline is None:
            baseline = outcome
        require(outcome == baseline, f"serial outcome, read or write parity differs in {arm}")
        workload_spill(arm_dir, arm)
        for _, _, table, scope, planning, observation, engine, reason, scans in audit_routes(arm_dir, arm):
            counts[arm, table, scope, planning, observation, engine, reason, scans] += 1
    with (directory / "routing-summary.tsv").open("w") as out:
        print("arm\ttable\tscope\tplanning\tobservation\tengine\treason\tprovider_scans\tcount", file=out)
        for cell, count in sorted(counts.items()):
            print(*cell, count, sep="\t", file=out)


def cache_state(data_root, manifest, mode):
    files = []
    data = data_root.resolve()
    for line in manifest.read_text().splitlines():
        relation, location, size = line.split("|")
        path = (data / location).resolve()
        require(path.is_file() and path.is_relative_to(data / "base"), f"invalid cache input {relation}")
        segments = [path, *sorted(part for part in path.parent.glob(path.name + ".*") if part.suffix[1:].isdigit())]
        require(all(part.resolve().is_relative_to(data / "base") for part in segments), f"invalid segment of {relation}")
        if mode == "prime":
            require(sum(part.stat().st_size for part in segments) == int(size), f"wrong prepared size for {relation}")
        files.extend(segments)
    require(len(files) >= 4, "missing TAOBench heap or index files")
    values = prepare_cache(files, "warm") if mode == "prime" else (resident(files),)
    print(*values, sep="\t")


def summary(directory, purpose):
    trace = (directory / "requests.trace.sha256").read_bytes()
    with (directory / "requests.trace").open() as src:
        _, workers, warmup, suffix = src.readline().split()
        read_counts = Counter()
        read_keys = {"O": set(), "E": set()}
        for line in src:
            if line.startswith(("O 1 ", "E 1 ")):
                table, _, id1, id2, edge_type, *_ = line.split(maxsplit=6)
                read_counts[table] += 1
                read_keys[table].add((id1,) if table == "O" else (id1, id2, edge_type))
    with (directory / "trace-read-coverage.tsv").open("w") as out:
        print("table\treads_including_warmup\tdistinct_keys", file=out)
        for table, label in (("O", "objects"), ("E", "edges")):
            print(label, read_counts[table], len(read_keys[table]), sep="\t", file=out)
    rounds = sorted(directory.glob("round-*"))
    require(bool(rounds), "missing comparison rounds")
    metrics = {arm: [] for arm in ARMS}
    rows_to_write = []
    spill_rows = []
    for round_dir in rounds:
        for arm in ARMS:
            arm_dir = round_dir / arm
            require((arm_dir / "input.sha256").read_bytes() == trace,
                    f"input digest differs for {round_dir.name}/{arm}")
            with (arm_dir / "metrics.tsv").open() as src:
                metrics_rows = list(csv.DictReader(src, delimiter="\t"))
            total, = [row for row in metrics_rows if row["kind"] == "all"]
            require(int(total["attempted"]) == int(workers) * int(suffix),
                    f"request count differs for {round_dir.name}/{arm}")
            require(sum(int(total[key]) for key in ("ok", "miss", "other_error")) ==
                    int(total["attempted"]), "outcome totals are inconsistent")
            require(float(total["seconds"]) > 0, "invalid duration")
            require(int(total["adapter_error"]) == int(total["not_implemented"]) == 0,
                    f"adapter failed for {round_dir.name}/{arm}")
            require((arm_dir / "final-content.sha256").stat().st_size > 0, "missing object/edge digests")
            require(len((arm_dir / "statuses.tsv").read_bytes().splitlines()) == int(workers) * (int(warmup) + int(suffix)),
                    "request outcome or warmup boundary missing")
            metrics[arm].append(total)
            rows_to_write.append((round_dir.name, arm, total))
            spill_rows.append((round_dir.name, arm, *workload_spill(arm_dir, arm)))

    audited = rounds[0] if purpose == "smoke" else directory / "matched-correctness"
    audited_replay(audited, trace, int(workers) * (int(warmup) + int(suffix)))
    if "\nprofile=a\n" in (directory / "identity.txt").read_text():
        stock_digest = (audited / ARMS[0] / "final-content.sha256").read_bytes()
        require(stock_digest != (directory / "base-content.sha256").read_bytes(), "no write effects recorded for profile A")
    for mode in MODES:
        control = (directory / "wire" / f"{mode}.json").read_bytes()
        require(control == (directory / "wire/postgresql.json").read_bytes(), f"mixed wire replay differs in {mode}")

    with (directory / "workload-spill.tsv").open("w") as out:
        print("round\tarm\ttemp_files\ttemp_bytes", file=out)
        for row in spill_rows:
            print(*row, sep="\t", file=out)

    with (directory / "runs.tsv").open("w") as dest:
        columns = [key for key in rows_to_write[0][2] if key != "kind"]
        writer = csv.writer(dest, delimiter="\t", lineterminator="\n")
        writer.writerow(["round", "arm", *columns])
        for round_name, arm, row in rows_to_write:
            writer.writerow([round_name, arm, *(row[key] for key in columns)])

    with (directory / "summary.tsv").open("w") as dest:
        writer = csv.writer(dest, delimiter="\t", lineterminator="\n")
        writer.writerow(["arm", "execution", "runs", "median_ok_per_sec", "min_ok_per_sec", "max_ok_per_sec",
                         "median_p50_us", "median_p95_us", "median_p99_us", "misses", "other_errors"])
        for arm, rows in metrics.items():
            rates = [float(row["ok_per_second"]) for row in rows]
            quantiles = [statistics.median(float(row[key]) for row in rows)
                         for key in ("p50_us", "p95_us", "p99_us")]
            counts = Counter()
            for row in rows:
                counts.update({key: int(row[key]) for key in ("miss", "other_error")})
            writer.writerow([arm, "audited" if purpose == "smoke" else "timed",
                             len(rows), statistics.median(rates), min(rates), max(rates),
                             *quantiles, counts["miss"], counts["other_error"]])
    if purpose == "timed":
        paired_deltas(directory, metrics)


if __name__ == "__main__":
    operation, path, *args = sys.argv[1:]
    if operation == "probe":
        make_probe(Path(path))
    elif operation == "diagnostics":
        diagnostics(Path(path))
    elif operation == "summary":
        summary(Path(path), *args)
    elif operation == "types":
        typed_results(Path(path))
    elif operation == "cache":
        cache_state(Path(path), Path(args[0]), args[1])
    else:
        raise SystemExit(f"Unknown evidence operation {operation}")
