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

from protocol import batch, checked, connect, data_rows, message, one_value, query, send, sql
from session_load import Background, await_sessions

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
CACHE_RESIDENT_PPM = 8
CONCURRENT_QUERIES = 9
MEMORY_BYTES = 10
SPILL_BYTES = 11
FETCH_ROWS = 13
PROPOSAL_NS = 16
# The native analytic read that other sessions run while a multi-session gate is checked.
LOAD = SUBJECT.replace("id >= 580001", "id >= 190001")
FOUR = 4
# The QIB-06 pilot's envelope (tools/phase7/qib06/contract.py): server memory and the provider's spill limit.
MEMORY_MAX_KIB = 8 * 1024 * 1024
SPILL_MAX_BYTES = 512 * 1024 * 1024
PAGE = os.sysconf("SC_PAGE_SIZE")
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

# A session connected to another database counts as well (PQ-88): the connection limit bounds the whole server, and
# its sessions share the host. The read attests two connections and keeps PostgreSQL's plan.
with connect(directory / "socket", database=b"template1") as elsewhere:
    warm(files)
    with connect(directory / "socket") as wire:
        prepare(wire, "qualified")
        await_sessions(wire, 2)
        rows, _ = timed(wire, SUBJECT)
        facts, workload = decision(wire)
        assert rows == reference, rows
        assert (facts["engine"], facts["reason"], facts["provider_scans"]) == ("postgresql", "profile_unknown", "0"), facts
        assert workload[CONCURRENT_QUERIES] == 2, facts
        report["other_database"] = facts

# Four connected sessions (PQ-88). Windows fitted under that load hold the read, so DuckDB runs it while three other
# sessions run the native analytic read: first on a new private instance, then on the reused one. The site attests
# four sessions for each request. Every backend's peak memory and the provider's declared memory and spill are kept.
time.sleep(0.2)
warm(files)
four = {"reads": []}
with Background(directory / "socket", SETTINGS, LOAD, FOUR - 1) as load:
    with connect(directory / "socket") as wire:
        prepare(wire, "qualified")
        await_sessions(wire, FOUR)
        pid = int(one_value(wire, "SELECT pg_backend_pid()"))
        for instance in ("fresh", "reused"):
            start = perf_counter_ns()
            wire.write(message(b"Q", SUBJECT.encode() + b"\0"))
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
            assert data_rows(checked(replies)) == reference, replies
            facts, workload = decision(wire)
            assert (facts["engine"], facts["reason"], facts["provider_scans"]) == ("duckdb", "selected", "1"), facts
            assert workload[CONCURRENT_QUERIES] == FOUR and f"-{instance}-{FOUR}s-" in facts["profile"], facts
            assert workload[SPILL_BYTES] <= SPILL_MAX_BYTES, facts
            four["reads"].append({"instance": instance, "receipt": facts, "first_row_ms": (first - start) / 1e6,
                                  "completion_ms": (finish - start) / 1e6, "declared_memory_bytes": workload[MEMORY_BYTES],
                                  "declared_spill_bytes": workload[SPILL_BYTES]})
        # Every backend's peak resident memory, which counts the shared buffers it touched, is an upper bound of the
        # memory the four sessions used together. The delegated backend wrote no more than the spill limit.
        backends = {str(backend): process_status(backend) for backend in [pid, *load.pids]}
        four["backends"] = backends
        four["delegated_backend"] = str(pid)
        four["aggregate_peak_resident_kib"] = sum(value["peak_resident_kib"] for value in backends.values())
        assert four["aggregate_peak_resident_kib"] <= MEMORY_MAX_KIB, four
        assert backends[str(pid)]["written_bytes"] <= SPILL_MAX_BYTES, four
report["four_sessions"] = four

# Exhausted capacity: two of four connected sessions ask at once. The site has one cluster-wide slot, so the read that
# asks while the other holds it is refused with `capacity`, and PostgreSQL runs it with the same rows.
with connect(directory / "socket") as observer:
    wait_alone(observer)
time.sleep(0.2)
warm(files)
report["capacity"] = []
with Background(directory / "socket", SETTINGS, LOAD, FOUR - 2):
    with connect(directory / "socket") as holder, connect(directory / "socket") as contender:
        prepare(holder, "qualified")
        prepare(contender, "qualified")
        await_sessions(holder, FOUR)
        for _ in range(3):
            holder.write(sql(SUBJECT))
            holder.flush()
            # The holder takes the slot in its proposal and keeps it while DuckDB runs. The contender asks once the
            # site shows the slot held.
            for _ in range(500):
                if one_value(contender, "SHOW qi_select_test.capacity") == b"held":
                    break
                time.sleep(0.002)
            else:
                raise RuntimeError("the holder did not take the capacity slot")
            refused_rows, _ = timed(contender, SUBJECT)
            held_rows = data_rows(checked(batch(holder)))
            held, _ = decision(holder)
            refused, refused_workload = decision(contender)
            assert held_rows == refused_rows == reference, (held_rows, refused_rows)
            assert (held["engine"], held["reason"]) == ("duckdb", "selected"), held
            assert (refused["engine"], refused["reason"], refused["provider_scans"]) == (
                "postgresql", "capacity", "0") and not refused_workload, refused
            report["capacity"].append({"holder": held, "refused": refused})

# Three connected sessions: no window was fitted for that load, so the read keeps PostgreSQL's plan after the provider
# planned its candidate.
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
print(json.dumps({"four_sessions": report["four_sessions"]["reads"],
                  "aggregate_peak_resident_kib": report["four_sessions"]["aggregate_peak_resident_kib"]}, indent=2))
print("One session (warm cohort) and four sessions selected DuckDB. The cooler cohort, two and three connected"
      " sessions, a contender for the occupied slot (capacity), a partial cursor read and a partial Bind fell back to"
      " PostgreSQL, a generic plan was uncalibrated, and an oid constant was not sampled as a relation.")
