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
from qualified_protocol import receipt

socket_directory, data = sys.argv[1], Path(sys.argv[2])
subject = "SELECT k FROM cap_signal WHERE k < 0"
with connect(socket_directory) as observer:
    for setting in ("default_transaction_read_only=on", "pg_qi.routing_mode=qualified"):
        query(observer, "SET " + setting)
    assert data_rows(query(observer, subject)) == []
    decision = receipt(observer)
    assert b";engine=duckdb;" in decision and b";delivery=streaming;" in decision, decision
    io_method = one_value(observer, "SELECT coalesce((SELECT setting FROM pg_settings WHERE name = 'io_method'), 'none')")
    postmaster = int((data / "postmaster.pid").read_text().split()[0])
    with connect(socket_directory) as victim:
        for setting in ("default_transaction_read_only=on", "pg_qi.routing_mode=qualified"):
            query(victim, "SET " + setting)
        pid = int(one_value(victim, "SELECT pg_backend_pid()"))
        victim.write(sql(subject))
        victim.flush()
        # Kill the postmaster while the read waits for I/O, or after three seconds where reads do not wait.
        state, started = [], time.monotonic()
        while time.monotonic() - started < 3:
            state = data_rows(query(observer, "SELECT state, wait_event_type, wait_event FROM pg_stat_activity "
                                              f"WHERE pid = {pid}"))
            if state and state[0][1] == b"IO":
                break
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
        print(f"io_method={io_method.decode()}: the backend {'waited for I/O' if state and state[0][1] == b'IO' else 'ran'}"
              f" when the postmaster died and exited {time.monotonic() - killed:.3f} s later")
