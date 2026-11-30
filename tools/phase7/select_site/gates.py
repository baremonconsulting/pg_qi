"""Check the calibrated site's runtime gates on real sessions and time declined proposals."""

import json
import os
import struct
import sys
import time
from pathlib import Path
from statistics import median
from time import perf_counter_ns

from protocol import checked, connect, data_rows, message, one_value, query, send

SUBJECT = (
    "SELECT count(DISTINCT aa), count(DISTINCT ab), count(DISTINCT ac), count(DISTINCT ad), "
    "count(DISTINCT ae), count(DISTINCT af), count(DISTINCT ag), "
    "0.99999999999999999999999999999999999999::numeric AS amount FROM comparison_heap WHERE id >= 580001"
)
SETTINGS = (
    "max_parallel_workers_per_gather=0", "enable_presorted_aggregate=off",
    "plan_cache_mode=force_custom_plan", "work_mem='4MB'", "jit=off",
    "default_transaction_read_only=on", "duckdb.force_execution=off",
)
# Positions in the receipt's workload, as in QiBenefitWorkloadAxis.
CONCURRENT_QUERIES = 9
FETCH_ROWS = 13
PROPOSAL_NS = 16
PAIRS = int(os.getenv("PGQI_GATE_PAIRS", "8"))

directory = Path(sys.argv[1])
data = Path(os.environ["PGQI_BENCH_DATA"])
page_buffer = bytearray(4 * 1024 * 1024)


def warm(files):
    for path in files:
        with path.open("rb", buffering=0) as source:
            while source.readinto(page_buffer):
                pass


def prepare(wire, routing):
    for setting in SETTINGS:
        query(wire, "SET " + setting)
    query(wire, "SET pg_qi.routing_mode=" + routing)


def decision(wire):
    facts = dict(field.split("=", 1) for field in one_value(wire, "SHOW pg_qi.qualified_evidence").decode().split(";"))
    return facts, [int(value) for value in facts.get("workload", "").split(",") if value]


def timed(wire, statement):
    start = perf_counter_ns()
    rows = data_rows(query(wire, statement))
    return rows, (perf_counter_ns() - start) / 1e6


def wait_alone(observer):
    # The observer's backend is the only client left once the previous session has exited.
    for _ in range(500):
        if one_value(observer, "SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend'") == b"1":
            return
        time.sleep(0.01)
    raise RuntimeError("a previous session is still connected")


with connect(directory / "socket") as wire:
    files = [data / name.decode() for (name,) in data_rows(query(wire, (directory / "cache-files.sql").read_text()))]
report = {}

# Control: with one connected session the calibrated region selects DuckDB.
time.sleep(0.2)
warm(files)
with connect(directory / "socket") as wire:
    prepare(wire, "qualified")
    reference, _ = timed(wire, SUBJECT)
    facts, workload = decision(wire)
    assert (facts["engine"], facts["reason"]) == ("duckdb", "selected"), facts
    assert workload[CONCURRENT_QUERIES] == 1, facts
    report["control"] = facts

# A second connected session takes the site outside the concurrency it was calibrated for. The provider
# still plans its candidate, so each declined run pays the proposal before PostgreSQL executes it.
with connect(directory / "socket") as observer:
    native, declined, proposals = [], [], []
    for pair in range(PAIRS):
        for routing in ("off", "qualified") if pair % 2 == 0 else ("qualified", "off"):
            wait_alone(observer)
            warm(files)
            with connect(directory / "socket") as wire:
                prepare(wire, routing)
                rows, elapsed = timed(wire, SUBJECT)
                assert rows == reference, rows
                if routing == "off":
                    native.append(elapsed)
                    continue
                facts, workload = decision(wire)
                assert (facts["engine"], facts["reason"], facts["beneficial"]) == (
                    "postgresql", "profile_unknown", "unknown"), facts
                assert workload[CONCURRENT_QUERIES] == 2 and facts["provider_scans"] == "0", facts
                declined.append(elapsed)
                proposals.append(workload[PROPOSAL_NS] / 1e6)
    report["concurrency"] = facts
    report["declined_proposal"] = {
        "pairs": PAIRS,
        "native_median_ms": median(native),
        "declined_median_ms": median(declined),
        "median_overhead_ms": median(d - n for d, n in zip(declined, native)),
        "proposal_median_ms": median(proposals),
        "proposal_max_ms": max(proposals),
    }
    wait_alone(observer)

# A partial cursor read is outside the calibrated invocation and fetch demand. No confirmed window could hold it, so
# the site refuses it before it samples storage or the provider plans a candidate, and it stays in PostgreSQL. The
# partial Bind below isolates the fetch demand.
warm(files)
with connect(directory / "socket") as wire:
    prepare(wire, "qualified")
    query(wire, "BEGIN READ ONLY")
    query(wire, "DECLARE gate NO SCROLL CURSOR FOR " + SUBJECT)
    rows, _ = timed(wire, "FETCH 1 FROM gate")
    assert rows == reference, rows
    facts, workload = decision(wire)
    assert (facts["engine"], facts["reason"], facts["invocation"], facts["proposals"]) == (
        "postgresql", "site_scope", "cursor", "0"), facts
    assert not workload, facts
    query(wire, "COMMIT")
    report["partial_cursor"] = facts

# The plan's relation OIDs also list every oid and regclass constant. The site samples only the relations the plan
# reads, so a constant that names no relation is no storage refusal. The higher threshold keeps the native plan's
# cost inside the confirmed windows with the added filter, so the request passes the site's window screen.
oid_subject = SUBJECT.replace("id >= 580001", "id >= 840001") + " AND id::oid <> 25"
warm(files)
with connect(directory / "socket") as wire:
    prepare(wire, "off")
    oid_reference, _ = timed(wire, oid_subject)
warm(files)
with connect(directory / "socket") as wire:
    prepare(wire, "qualified")
    rows, _ = timed(wire, oid_subject)
    assert rows == oid_reference, rows
    facts, _ = decision(wire)
    assert facts["engine"] == "postgresql" and facts["reason"] not in ("site_storage", "site_scope", "capacity"), facts
    report["oid_constant"] = facts

# Both forms are delegated, and DuckDB really scans the heap: with duckdb.log_pg_explain, pg_duckdb reports the
# PostgreSQL scan it runs for DuckDB, with that scan's query text and plan, as a notice.
AMOUNT = b"0.99999999999999999999999999999999999999"
statement = (b"bench\0" + SUBJECT.replace("0.99999999999999999999999999999999999999::numeric", "$2")
             .replace("id >= 580001", "id >= $1").encode() + b"\0" + struct.pack("!HII", 2, 20, 1700))
bound = (b"\0bench\0" + struct.pack("!HHHHIqI", 2, 1, 0, 2, 8, 580001, len(AMOUNT)) + AMOUNT + struct.pack("!H", 0))
report["duckdb_scan"] = {}
for form in ("literal", "bind"):
    warm(files)
    with connect(directory / "socket") as wire:
        prepare(wire, "qualified")
        query(wire, "SET duckdb.log_pg_explain=on")
        if form == "literal":
            replies = query(wire, SUBJECT)
        else:
            checked(send(wire, message(b"P", statement), message(b"S")), b"I")
            replies = checked(send(wire, message(b"B", bound), message(b"E", b"\0" + struct.pack("!I", 0)),
                                   message(b"S")), b"I")
        assert data_rows(replies) == reference, (form, data_rows(replies))
        facts, _ = decision(wire)
        assert (facts["engine"], facts["reason"], facts["provider_scans"], facts["invocation"]) == (
            "duckdb", "selected", "1", "simple" if form == "literal" else "custom_bind"), facts
        scans = []
        for kind, payload in replies:
            fields = {field[:1]: field[1:] for field in payload.split(b"\0") if field} if kind == b"N" else {}
            if fields.get(b"M", b"").startswith(b"(PGDuckDB/PostgresTableReader)"):
                scans.append(fields[b"M"].decode())
        assert len(scans) == 1 and "FROM public.comparison_heap" in scans[0] and "EXECUTING:" in scans[0], scans
        report["duckdb_scan"][form] = {"receipt": facts, "scan": scans[0]}

# A row limit on Execute makes the fitted Bind form a partial read. Its invocation, protocol and settings are inside
# the confirmed windows, so only its fetch demand is outside them, and the site refuses it with site_scope before the
# provider plans a candidate.
warm(files)
with connect(directory / "socket") as wire:
    prepare(wire, "qualified")
    checked(send(wire, message(b"P", statement), message(b"S")), b"I")
    replies = checked(send(wire, message(b"B", bound), message(b"E", b"\0" + struct.pack("!I", 1)),
                           message(b"S")), b"I")
    assert data_rows(replies) == reference and any(kind == b"s" for kind, _ in replies), replies
    facts, workload = decision(wire)
    assert (facts["engine"], facts["reason"], facts["invocation"], facts["proposals"]) == (
        "postgresql", "site_scope", "custom_bind", "0"), facts
    assert not workload, facts
    report["partial_bind"] = facts

# PostgreSQL switches a prepared statement to a generic plan when that looks cheaper. The Bind form's generic plan
# estimates its rows without the bound value, so its native cost is below every confirmed window: the planner attaches
# no carrier, no site or provider is asked, and the receipt says uncalibrated.
warm(files)
with connect(directory / "socket") as wire:
    prepare(wire, "qualified")
    query(wire, "SET plan_cache_mode=force_generic_plan")
    checked(send(wire, message(b"P", statement), message(b"S")), b"I")
    replies = checked(send(wire, message(b"B", bound), message(b"E", b"\0" + struct.pack("!I", 0)),
                           message(b"S")), b"I")
    assert data_rows(replies) == reference, data_rows(replies)
    generic = one_value(wire, "SHOW pg_qi.qualified_evidence")
    assert generic == b"not_observed;reason=uncalibrated;engine=postgresql", generic
    report["generic_bind"] = generic.decode()

(directory / "gates-report.json").write_text(json.dumps(report, indent=2) + "\n")
print(json.dumps(report["declined_proposal"], indent=2))
print("One session selected DuckDB. A second connected session, a partial cursor read and a partial Bind fell back to"
      " PostgreSQL, a generic plan was uncalibrated, and an oid constant was not sampled as a relation.")
