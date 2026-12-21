"""Other sessions that load the server while a measured or gated read runs (PQ-88)."""

import threading
import time
from contextlib import ExitStack

from protocol import connect, one_value, query

# The client connections of the whole server, counted as the measured site attests them for a request. A backend
# that is exiting still counts until it has left the process array, as it does for the site.
CONNECTIONS = "SHOW qi_select_test.connections"


def admitted(stack, socket, timeout=180):
    """Connect once a connection slot is free.

    A backend whose client has closed keeps its slot until it has exited, so with max_connections at the measured
    limit a new session can be refused with a FATAL error before ReadyForQuery. It retries for at most a minute.
    """
    for _ in range(6000):
        try:
            return stack.enter_context(connect(socket, timeout=timeout))
        except EOFError:
            time.sleep(0.01)
    raise RuntimeError("no connection slot became free")


def settle(socket):
    """Wait until every earlier session has left, so the next block starts with all its connection slots."""
    with ExitStack() as stack:
        wire = admitted(stack, socket)
        for _ in range(6000):
            if int(one_value(wire, CONNECTIONS)) == 1:
                return
            time.sleep(0.01)
    raise RuntimeError("earlier sessions are still connected")


class Background:
    """Keeps `count` other sessions connected and running `statement` with routing off until the block ends.

    They never take the site's capacity slot. They are a heavy native load beside the read that is measured or
    gated, not a bound on what other sessions can do. `pids` names their backends once the block has started.
    """

    def __init__(self, socket, settings, statement, count):
        self.socket, self.settings, self.statement = socket, settings, statement
        self.stop = threading.Event()
        self.started = threading.Barrier(count + 1)
        self.threads = [threading.Thread(target=self.load, daemon=True) for _ in range(count)]
        self.errors = []
        self.pids = []

    def __enter__(self):
        if self.threads:
            settle(self.socket)
        for thread in self.threads:
            thread.start()
        try:
            self.started.wait(timeout=180)
        except threading.BrokenBarrierError:
            self.__exit__(None, None, None)
            raise
        return self

    def load(self):
        try:
            with ExitStack() as stack:
                wire = admitted(stack, self.socket)
                for setting in self.settings:
                    query(wire, "SET " + setting)
                query(wire, "SET pg_qi.routing_mode = off")
                self.pids.append(int(one_value(wire, "SELECT pg_backend_pid()")))
                self.started.wait(timeout=180)
                while not self.stop.is_set():
                    query(wire, self.statement)
        except Exception as error:  # reported when the block ends
            self.errors.append(error)
            self.started.abort()

    def __exit__(self, kind, value, trace):
        self.stop.set()
        for thread in self.threads:
            thread.join(timeout=180)
        if kind is None:
            assert not self.errors and not any(thread.is_alive() for thread in self.threads), self.errors
        return False


def await_sessions(wire, sessions):
    """The site attests the server's client connections for each request; start once exactly this many count."""
    for _ in range(3000):
        if int(one_value(wire, CONNECTIONS)) == sessions:
            return
        time.sleep(0.01)
    raise RuntimeError(f"the server did not reach {sessions} client connections")
