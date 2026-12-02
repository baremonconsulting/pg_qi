"""The postmaster dies while a delegated stream's scan call runs inside DuckDB.

From PostgreSQL 18, I/O workers serve the reads that miss shared buffers, and the backend waits for them. A process
exit in that wait does not unwind DuckDB's call, which holds the read's client context lock, so the backend must not
take that lock again while it exits. It has to exit as a native read does, which lets the server start again.
Usage: qualified_exit.py SOCKET_DIRECTORY DATA_DIRECTORY
"""

import os
import signal
import sys
import time
from pathlib import Path

from protocol import connect, data_rows, one_value, query, sql

socket_directory, data = sys.argv[1], Path(sys.argv[2])
subject = "SELECT k FROM cap_signal WHERE k < 0"
with connect(socket_directory) as observer:
    assert Path(one_value(observer, "SHOW data_directory").decode()).resolve() == data.resolve()
    io_method = one_value(observer, "SELECT coalesce((SELECT setting FROM pg_settings WHERE name = 'io_method'), 'none')")
    postmaster = int((data / "postmaster.pid").read_text().split()[0])
    server_log = Path(socket_directory).parent / "postmaster.log"
    with connect(socket_directory) as target, server_log.open("rb") as log:
        for setting in (
            "default_transaction_read_only=on", "pg_qi.routing_mode=qualified",
            "duckdb.force_execution=off", "duckdb.log_pg_explain=on", "log_min_messages=notice",
        ):
            query(target, "SET " + setting)
        pid = int(one_value(target, "SELECT pg_backend_pid()"))
        prefix = f"[{pid}]".encode()
        log.seek(0, os.SEEK_END)
        target.write(sql(subject))
        target.flush()
        # Require a scan from this execution and an active target. Worker I/O
        # builds must also reach the wait that this case is intended to cover.
        started = time.monotonic()
        scan_seen = False
        state = []
        while time.monotonic() - started < 5:
            scan_seen |= any(
                prefix in line and b"(PGDuckDB/PostgresTableReader)" in line for line in log.readlines()
            )
            state = data_rows(query(observer, "SELECT state, wait_event_type, wait_event, query "
                                              f"FROM pg_stat_activity WHERE pid = {pid}"))
            if state and state[0][0] == b"active" and state[0][3] == subject.encode() and scan_seen:
                if io_method != b"worker" or state[0][1:3] == (b"IO", b"AioIoCompletion"):
                    break
            time.sleep(0.001)
        else:
            print(f"NOT_RUN pid={pid} io_method={io_method.decode()} scan={scan_seen} state={state}", flush=True)
            raise SystemExit(1)
        print(f"Target pid={pid} engine=duckdb io_method={io_method.decode()} wait={state[0][2]!r}", flush=True)
        os.kill(postmaster, signal.SIGKILL)
        killed = time.monotonic()
        while time.monotonic() - killed < 30:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            wchan = Path(f"/proc/{pid}/wchan")
            waiting = wchan.read_text() if wchan.exists() else "unknown"
            os.kill(pid, signal.SIGKILL)
            raise AssertionError(f"backend {pid} still ran 30 s after the postmaster died, in {waiting}; "
                                 f"before the kill it was {state}")
        print(f"Target backend exited after {time.monotonic() - killed:.3f} s")
