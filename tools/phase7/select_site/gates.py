"""Check the calibrated site's runtime gates on real sessions and time declined proposals."""

import ctypes
import json
import mmap
import os
import struct
import sys
import time
from pathlib import Path
from statistics import median
from time import perf_counter_ns

from measurement_plan import GROUPED_CONTROL_VALUE, backend_affinity, calibration_affinity
from grouped_subject import grouped_select
from protocol import batch, checked, connect, data_rows, message, one_value, query, send, sql
from session_load import Background, await_sessions

SUBJECT = (
    "SELECT count(DISTINCT aa), count(DISTINCT ab), count(DISTINCT ac), count(DISTINCT ad), "
    "count(DISTINCT ae), count(DISTINCT af), count(DISTINCT ag), "
    "0.99999999999999999999999999999999999999::numeric AS amount FROM comparison_heap WHERE id >= 580001"
)
directory = Path(sys.argv[1])
calibration = json.loads((directory / "calibration.json").read_text())
family = calibration.get("family", "triple")
if family == "grouped":
    SUBJECT = grouped_select(f"BIGINT '{GROUPED_CONTROL_VALUE}'")
SETTINGS = (
    "max_parallel_workers_per_gather=0", "enable_presorted_aggregate=off",
    "plan_cache_mode=force_custom_plan", "work_mem='4MB'", "jit=off",
    "default_transaction_read_only=on", "duckdb.force_execution=off",
)
# Positions in the receipt's workload, as in QiBenefitWorkloadAxis.
CACHE_RESIDENT_PPM = 8
CONCURRENT_QUERIES = 9
MEMORY_BYTES = 10
SPILL_BYTES = 11
FETCH_ROWS = 13
PROPOSAL_NS = 16
# The native analytic read that other sessions run while a multi-session gate is checked.
LOAD = grouped_select("BIGINT '190001'") if family == "grouped" else SUBJECT.replace("id >= 580001", "id >= 190001")
FOUR = 4
UNCALIBRATED = "not_observed;reason=uncalibrated;engine=postgresql"
# The QIB-06 pilot's envelope (tools/phase7/qib06/contract.py): server memory and the provider's spill limit.
MEMORY_MAX_KIB = 8 * 1024 * 1024
SPILL_MAX_BYTES = 512 * 1024 * 1024
PAGE = os.sysconf("SC_PAGE_SIZE")
PAIRS = int(os.getenv("PGQI_GATE_PAIRS", "8"))
AMOUNT = b"0.99999999999999999999999999999999999999"
STATEMENT = (b"bench\0" + SUBJECT.replace(AMOUNT.decode() + "::numeric", "$2")
             .replace("id >= 580001", "id >= $1").encode() + b"\0" + struct.pack("!HII", 2, 20, 1700))
BOUND = (b"\0bench\0" + struct.pack("!HHHHIqI", 2, 1, 0, 2, 8, 580001, len(AMOUNT)) + AMOUNT + struct.pack("!H", 0))
if family == "grouped":
    STATEMENT = b"bench\0" + grouped_select("$1").encode() + b"\0" + struct.pack("!HI", 1, 20)
    BOUND = b"\0bench\0" + struct.pack("!HHHIqH", 1, 1, 1, 8, GROUPED_CONTROL_VALUE, 0)

data = Path(os.environ["PGQI_BENCH_DATA"])
page_buffer = bytearray(4 * 1024 * 1024)
cpu_affinity = calibration_affinity(calibration)
if cpu_affinity is None:
    raise ValueError("live gates need the calibration's backend CPU affinity")
cpu_count = len(cpu_affinity)


def warm(files):
    for path in files:
        with path.open("rb", buffering=0) as source:
            while source.readinto(page_buffer):
                pass


def prepare(wire, routing):
    observed_affinity = backend_affinity(wire)
    if observed_affinity != cpu_affinity:
        raise ValueError(f"backend affinity {observed_affinity} differs from calibration {cpu_affinity}")
    for setting in SETTINGS:
        query(wire, "SET " + setting)
    query(wire, "SET pg_qi.routing_mode=" + routing)


def decision(wire, allow_uncalibrated=False):
    raw = one_value(wire, "SHOW pg_qi.qualified_evidence").decode()
    if allow_uncalibrated and raw == UNCALIBRATED:
        return {"engine": "postgresql", "reason": "uncalibrated", "raw": raw}, []
    facts = dict(field.split("=", 1) for field in raw.split(";"))
    return facts, [int(value) for value in facts.get("workload", "").split(",") if value]


def check_capacity(facts):
    assert (facts["engine"], facts["reason"], facts["proposals"], facts["provider_scans"]) == (
        "postgresql", "capacity", "0", "0"), facts
    assert "workload" not in facts, facts


def native_rows(replies):
    assert not any(kind == b"N" and b"(PGDuckDB/PostgresTableReader)" in payload for kind, payload in replies)
    return data_rows(replies)


def check_cursor_refusal(facts, workload, reason):
    if facts.get("raw") != UNCALIBRATED:
        assert (facts["engine"], facts["reason"], facts["invocation"], facts["proposals"],
                facts["provider_scans"]) == ("postgresql", reason, "cursor", "0", "0"), facts
    assert not workload, facts


def timed(wire, statement):
    start = perf_counter_ns()
    rows = data_rows(query(wire, statement))
    return rows, (perf_counter_ns() - start) / 1e6


def timed_exchange(wire, *messages):
    payload = b"".join(messages)
    start = perf_counter_ns()
    wire.write(payload)
    wire.flush()
    replies, first = [], None
    while True:
        kind, size = struct.unpack("!cI", wire.read(5))
        replies.append((kind, wire.read(size - 4)))
        if kind == b"D" and first is None:
            first = perf_counter_ns()
        if kind == b"Z":
            break
    finish = perf_counter_ns()
    assert first is not None, replies
    return data_rows(checked(replies, b"I")), (first - start) / 1e6, (finish - start) / 1e6


def resident_ppm(files):
    """The resident share of the relation files' pages, from mincore, as the pilot measures its cohorts."""
    total = available = 0
    libc = ctypes.CDLL(None, use_errno=True)
    for file in files:
        with file.open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            if not size:
                continue
            pages = (size + PAGE - 1) // PAGE
            vector = (ctypes.c_ubyte * pages)()
            with mmap.mmap(stream.fileno(), size, access=mmap.ACCESS_COPY) as mapping:
                address = ctypes.addressof(ctypes.c_ubyte.from_buffer(mapping))
                if libc.mincore(ctypes.c_void_p(address), ctypes.c_size_t(size), vector):
                    raise OSError(ctypes.get_errno(), "mincore")
            total += pages
            available += sum(value & 1 for value in vector)
    return available * 1_000_000 // total


def cool(files):
    """The pilot's cooler cohort: read every file, then evict the first quarter of its pages."""
    warm(files)
    for path in files:
        pages = (path.stat().st_size // PAGE) // 4
        if pages:
            with path.open("rb") as stream:
                os.posix_fadvise(stream.fileno(), 0, pages * PAGE, os.POSIX_FADV_DONTNEED)
    prepared = resident_ppm(files)
    assert 500000 <= prepared < 900000, prepared
    return prepared


def process_status(pid):
    """Peak resident memory and bytes written of one backend, which the gate runs beside."""
    status = dict(line.split(":", 1) for line in Path(f"/proc/{pid}/status").read_text().splitlines() if ":" in line)
    io = dict(line.split(": ", 1) for line in Path(f"/proc/{pid}/io").read_text().splitlines())
    return {"peak_resident_kib": int(status["VmHWM"].split()[0]), "written_bytes": int(io["wchar"])}


def wait_alone(observer):
    # The observer's backend is the only client connection left, as the site counts them, once the previous
    # session has exited.
    for _ in range(500):
        if one_value(observer, "SHOW qi_select_test.connections") == b"1":
            return
        time.sleep(0.01)
    raise RuntimeError("a previous session is still connected")


with connect(directory / "socket") as wire:
    files = [data / name.decode() for (name,) in data_rows(query(wire, (directory / "cache-files.sql").read_text()))]
report = {"cpu_affinity": cpu_affinity}

# Control: with one connected session the calibrated region selects DuckDB.
time.sleep(0.2)
warm(files)
with connect(directory / "socket") as wire:
    prepare(wire, "qualified")
    await_sessions(wire, 1)
    reference, _ = timed(wire, SUBJECT)
    facts, workload = decision(wire)
    assert (facts["engine"], facts["reason"]) == ("duckdb", "selected"), facts
    assert workload[CONCURRENT_QUERIES] == 1, facts
    report["control"] = facts

# The same control in the pilot's cooler cohort (PQ-88). Every window was fitted with the relation resident, so the
# read stays outside them and keeps PostgreSQL's plan, with the same rows.
time.sleep(0.2)
prepared = cool(files)
with connect(directory / "socket") as wire:
    prepare(wire, "qualified")
    await_sessions(wire, 1)
    rows, _ = timed(wire, SUBJECT)
    facts, workload = decision(wire)
    assert rows == reference, rows
    assert (facts["engine"], facts["reason"], facts["provider_scans"]) == ("postgresql", "profile_unknown", "0"), facts
    assert workload[CONCURRENT_QUERIES] == 1 and workload[CACHE_RESIDENT_PPM] < 900000, facts
    report["cool_control"] = {"prepared_ppm": prepared, "receipt": facts}

# A second connected session reaches CPU capacity on a two-CPU backend. With spare CPUs the provider still
# plans a candidate for this load before the calibration refuses it.
with connect(directory / "socket") as observer:
    native, declined, proposals = [], [], []
    for pair in range(PAIRS):
        for routing in ("off", "qualified") if pair % 2 == 0 else ("qualified", "off"):
            wait_alone(observer)
            warm(files)
            with connect(directory / "socket") as wire:
                prepare(wire, routing)
                await_sessions(wire, 2)
                rows, elapsed = timed(wire, SUBJECT)
                assert rows == reference, rows
                if routing == "off":
                    native.append(elapsed)
                    continue
                facts, workload = decision(wire)
                if 2 >= cpu_count:
                    check_capacity(facts)
                else:
                    assert (facts["engine"], facts["reason"], facts["beneficial"]) == (
                        "postgresql", "profile_unknown", "unknown"), facts
                    assert workload[CONCURRENT_QUERIES] == 2 and facts["provider_scans"] == "0", facts
                    proposals.append(workload[PROPOSAL_NS] / 1e6)
                declined.append(elapsed)
    report["concurrency"] = facts
    report["declined_proposal"] = {
        "pairs": PAIRS,
        "native_median_ms": median(native),
        "declined_median_ms": median(declined),
        "median_overhead_ms": median(d - n for d, n in zip(declined, native)),
        "proposal_samples": len(proposals),
        "proposal_median_ms": median(proposals) if proposals else None,
        "proposal_max_ms": max(proposals) if proposals else None,
    }
    wait_alone(observer)

# A session connected to another database counts as well (PQ-88): the connection limit bounds the whole server, and
# its sessions share the host. Two connections keep PostgreSQL's plan.
with connect(directory / "socket", database=b"template1") as elsewhere:
    warm(files)
    with connect(directory / "socket") as wire:
        prepare(wire, "qualified")
        await_sessions(wire, 2)
        rows, _ = timed(wire, SUBJECT)
        facts, workload = decision(wire)
        assert rows == reference, rows
        if 2 >= cpu_count:
            check_capacity(facts)
        else:
            assert (facts["engine"], facts["reason"], facts["provider_scans"]) == (
                "postgresql", "profile_unknown", "0"), facts
            assert workload[CONCURRENT_QUERIES] == 2, facts
        report["other_database"] = facts

# With spare CPUs, fitted four-session windows select fresh and reused DuckDB instances under native background load.
# At CPU capacity both the literal and the typed Bind keep the native plan.
time.sleep(0.2)
warm(files)
four_saturated = FOUR >= cpu_count
four = {"mode": "cpu_saturation" if four_saturated else "delegation", "reads": []}
with Background(directory / "socket", SETTINGS, LOAD, FOUR - 1) as load:
    with connect(directory / "socket") as wire:
        prepare(wire, "qualified")
        await_sessions(wire, FOUR)
        pid = int(one_value(wire, "SELECT pg_backend_pid()"))
        for background_pid in load.pids:
            assert tuple(sorted(os.sched_getaffinity(background_pid))) == cpu_affinity, background_pid
        assert one_value(wire, "SHOW qi_select_test.capacity") == b"free"
        reads = (("literal", None), ("literal", None), ("bind", None)) if four_saturated else (
            ("literal", "fresh"), ("literal", "reused"))
        for sequence, (form, instance) in enumerate(reads, start=1):
            if form == "bind":
                checked(send(wire, message(b"P", STATEMENT), message(b"S")), b"I")
                rows, first_ms, completion_ms = timed_exchange(
                    wire, message(b"B", BOUND), message(b"E", b"\0" + struct.pack("!I", 0)), message(b"S"))
            else:
                rows, first_ms, completion_ms = timed_exchange(wire, sql(SUBJECT))
            assert rows == reference, (form, rows)
            facts, workload = decision(wire)
            read = {"form": form, "receipt": facts, "first_row_ms": first_ms, "completion_ms": completion_ms}
            if four_saturated:
                check_capacity(facts)
                assert facts["invocation"] == ("custom_bind" if form == "bind" else "simple"), facts
                assert one_value(wire, "SHOW qi_select_test.capacity") == b"free"
                read["sequence"] = sequence
            else:
                assert (facts["engine"], facts["reason"], facts["provider_scans"]) == ("duckdb", "selected", "1"), facts
                assert workload[CONCURRENT_QUERIES] == FOUR and f"-{instance}-{FOUR}s-" in facts["profile"], facts
                assert workload[SPILL_BYTES] <= SPILL_MAX_BYTES, facts
                read.update(instance=instance, declared_memory_bytes=workload[MEMORY_BYTES],
                            declared_spill_bytes=workload[SPILL_BYTES])
            four["reads"].append(read)
        # Summed peak resident memory also counts shared buffers and bounds the memory of the four sessions.
        backends = {str(backend): process_status(backend) for backend in [pid, *load.pids]}
        four["backends"] = backends
        four["delegated_backend"] = None if four_saturated else str(pid)
        four["aggregate_peak_resident_kib"] = sum(value["peak_resident_kib"] for value in backends.values())
        assert four["aggregate_peak_resident_kib"] <= MEMORY_MAX_KIB, four
        if not four_saturated:
            assert backends[str(pid)]["written_bytes"] <= SPILL_MAX_BYTES, four
report["four_sessions"] = four

# With spare CPUs the holder can take the one cluster-wide slot. A concurrent contender must keep the native plan.
report["capacity"] = []
report["capacity_mode"] = "cpu_saturation" if four_saturated else "single_slot"
if not four_saturated:
    with connect(directory / "socket") as observer:
        wait_alone(observer)
    time.sleep(0.2)
    warm(files)
    with Background(directory / "socket", SETTINGS, LOAD, FOUR - 2):
        with connect(directory / "socket") as holder, connect(directory / "socket") as contender:
            prepare(holder, "qualified")
            prepare(contender, "qualified")
            await_sessions(holder, FOUR)
            for _ in range(3):
                holder.write(sql(SUBJECT))
                holder.flush()
                # The contender asks once the site shows the slot held.
                for _ in range(500):
                    if one_value(contender, "SHOW qi_select_test.capacity") == b"held":
                        break
                    time.sleep(0.002)
                else:
                    raise RuntimeError("the holder did not take the capacity slot")
                refused_rows, _ = timed(contender, SUBJECT)
                held_rows = data_rows(checked(batch(holder)))
                held, _ = decision(holder)
                refused, _ = decision(contender)
                assert held_rows == refused_rows == reference, (held_rows, refused_rows)
                assert (held["engine"], held["reason"]) == ("duckdb", "selected"), held
                check_capacity(refused)
                report["capacity"].append({"holder": held, "refused": refused})

# Three connected sessions keep the native plan because of CPU capacity or a missing fitted window.
with connect(directory / "socket") as observer:
    wait_alone(observer)
time.sleep(0.2)
warm(files)
with Background(directory / "socket", SETTINGS, LOAD, 2):
    with connect(directory / "socket") as wire:
        prepare(wire, "qualified")
        await_sessions(wire, 3)
        rows, _ = timed(wire, SUBJECT)
        facts, workload = decision(wire)
        assert rows == reference, rows
        if 3 >= cpu_count:
            check_capacity(facts)
        else:
            assert (facts["engine"], facts["reason"]) == ("postgresql", "profile_unknown"), facts
            assert workload[CONCURRENT_QUERIES] == 3 and facts["provider_scans"] == "0", facts
report["three_sessions"] = facts
with connect(directory / "socket") as observer:
    wait_alone(observer)
time.sleep(0.2)

# A partial cursor read is outside the calibrated invocation and fetch demand. No confirmed window could hold it, so
# the site refuses it before it samples storage or the provider plans a candidate, and it stays in PostgreSQL. The
# partial Bind below isolates the fetch demand.
warm(files)
with connect(directory / "socket") as wire:
    prepare(wire, "qualified")
    if family == "grouped":
        query(wire, "SET duckdb.log_pg_explain=on")
        query(wire, "SET client_min_messages=notice")
    query(wire, "BEGIN READ ONLY")
    declared = query(wire, "DECLARE gate NO SCROLL CURSOR FOR " + SUBJECT)
    if family == "grouped":
        native_rows(declared)
        rows = native_rows(query(wire, "FETCH 1 FROM gate"))
    else:
        rows, _ = timed(wire, "FETCH 1 FROM gate")
    assert rows == reference[:1], rows
    facts, workload = decision(wire, allow_uncalibrated=family == "grouped")
    monitor_track = os.getenv("PGQI_MONITOR_TRACK", "")
    if monitor_track:
        assert one_value(wire, "SHOW pg_stat_statements.track").decode() == monitor_track
    # PGSS processes DECLARE as a nested utility. With track=top it supplies
    # no per-query timer for this cursor, so the router refuses before the site.
    reason = "capture" if monitor_track == "top" else "site_scope"
    check_cursor_refusal(facts, workload, reason)
    if family == "grouped":
        assert rows + native_rows(query(wire, "FETCH ALL FROM gate")) == reference
        remaining, workload = decision(wire, allow_uncalibrated=True)
        check_cursor_refusal(remaining, workload, reason)
        report["partial_cursor_remaining"] = remaining
    query(wire, "COMMIT")
    report["partial_cursor"] = facts

# The plan's relation OIDs also list every oid and regclass constant. The site samples only the relations the plan
# reads, so a constant that names no relation is no storage refusal. The higher threshold keeps the native plan's
# cost inside the confirmed windows with the added filter, so the request passes the site's window screen.
oid_subject = (grouped_select("BIGINT '840001' AND id::oid <> 25") if family == "grouped" else
               SUBJECT.replace("id >= 580001", "id >= 840001") + " AND id::oid <> 25")
warm(files)
with connect(directory / "socket") as wire:
    prepare(wire, "off")
    oid_reference, _ = timed(wire, oid_subject)
warm(files)
with connect(directory / "socket") as wire:
    prepare(wire, "qualified")
    if family == "grouped":
        query(wire, "SET duckdb.log_pg_explain=on")
        query(wire, "SET client_min_messages=notice")
        rows = native_rows(query(wire, oid_subject))
    else:
        rows, _ = timed(wire, oid_subject)
    assert rows == oid_reference, rows
    facts, _ = decision(wire, allow_uncalibrated=family == "grouped")
    if family == "grouped":
        # A changed grouped workload can leave the native window before the
        # provider sees the unsupported oid expression.
        assert facts["engine"] == "postgresql" and (facts.get("raw") == UNCALIBRATED or facts["provider_scans"] == "0"), facts
    else:
        assert facts["engine"] == "postgresql" and facts["reason"] not in ("site_storage", "site_scope", "capacity"), facts
    report["oid_constant"] = facts

# Both forms are delegated, and DuckDB really scans the heap: with duckdb.log_pg_explain, pg_duckdb reports the
# PostgreSQL scan it runs for DuckDB, with that scan's query text and plan, as a notice.
report["duckdb_scan"] = {}
for form in ("literal", "bind"):
    warm(files)
    with connect(directory / "socket") as wire:
        prepare(wire, "qualified")
        query(wire, "SET duckdb.log_pg_explain=on")
        if form == "literal":
            replies = query(wire, SUBJECT)
        else:
            checked(send(wire, message(b"P", STATEMENT), message(b"S")), b"I")
            replies = checked(send(wire, message(b"B", BOUND), message(b"E", b"\0" + struct.pack("!I", 0)),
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
        relation = "grouped_heap" if family == "grouped" else "comparison_heap"
        assert len(scans) == 1 and f"FROM public.{relation}" in scans[0] and "EXECUTING:" in scans[0], scans
        report["duckdb_scan"][form] = {"receipt": facts, "scan": scans[0]}

# A row limit on Execute makes the fitted Bind form a partial read. Its invocation, protocol and settings are inside
# the confirmed windows, so only its fetch demand is outside them, and the site refuses it with site_scope before the
# provider plans a candidate.
warm(files)
with connect(directory / "socket") as wire:
    prepare(wire, "qualified")
    checked(send(wire, message(b"P", STATEMENT), message(b"S")), b"I")
    replies = checked(send(wire, message(b"B", BOUND), message(b"E", b"\0" + struct.pack("!I", 1)),
                           message(b"S")), b"I")
    assert data_rows(replies) == reference[:1] and any(kind == b"s" for kind, _ in replies), replies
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
    checked(send(wire, message(b"P", STATEMENT), message(b"S")), b"I")
    replies = checked(send(wire, message(b"B", BOUND), message(b"E", b"\0" + struct.pack("!I", 0)),
                           message(b"S")), b"I")
    assert data_rows(replies) == reference, data_rows(replies)
    generic = one_value(wire, "SHOW pg_qi.qualified_evidence")
    if family == "grouped" and generic.startswith(b"sequence="):
        facts, _ = decision(wire)
        assert (facts["engine"], facts["reason"], facts["proposals"], facts["provider_scans"]) == (
            "postgresql", "site_scope", "0", "0"), facts
    else:
        assert generic == b"not_observed;reason=uncalibrated;engine=postgresql", generic
    report["generic_bind"] = generic.decode()

(directory / "gates-report.json").write_text(json.dumps(report, indent=2) + "\n")
print(json.dumps(report["declined_proposal"], indent=2))
print(json.dumps({"four_sessions": report["four_sessions"]["reads"],
                  "capacity_mode": report["capacity_mode"],
                  "aggregate_peak_resident_kib": report["four_sessions"]["aggregate_peak_resident_kib"]}, indent=2))
print("One session in the warm cohort selected DuckDB. Two and three connections kept PostgreSQL."
      " Four connections kept PostgreSQL at CPU capacity." if four_saturated else
      "One session in the warm cohort and four sessions with spare CPUs selected DuckDB."
      " Two and three connections and a contender for the occupied slot kept PostgreSQL.")
print("The cooler cohort, a partial cursor read and a partial Bind kept PostgreSQL."
      " A generic plan was uncalibrated and a relation-like oid constant had its expected receipt.")
