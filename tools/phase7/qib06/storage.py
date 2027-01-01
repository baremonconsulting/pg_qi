#!/usr/bin/env python3
"""Describe the storage below a pilot fixture and check that its single reads take the same time.

The cooler cells read evicted pages from the device of the fixture. The p99 of an arm is the 11th slowest of 1,080
short reads, and its limit is 50 us. A device with a wider spread decides the verdict in place of the compared arms.
The description belongs to the frozen run identity. The check is advice before a run and not a gate.
"""

import argparse
import json
import math
import mmap
import os
import random
import re
import time
from pathlib import Path


PAGE_BYTES = 8192
STEADY_RATIO = 1.5
STEADY_MAX_NS = 2_000_000
QUEUE_SETTINGS = ("nr_requests", "optimal_io_size", "read_ahead_kb", "rotational", "scheduler")


def mount_id(path):
    """Ask the kernel for the mount it uses, because a later mount can hide the one with the longest matching path."""
    descriptor = os.open(path, os.O_PATH)
    try:
        return re.search(r"^mnt_id:\s*(\d+)$", Path(f"/proc/self/fdinfo/{descriptor}").read_text(), re.M)[1]
    finally:
        os.close(descriptor)


def describe(path, root=Path("/")):
    """Return the mount that holds path and the queue settings of its disk.

    queue is None where the mount has no block device number, as with tmpfs, overlay and btrfs.
    """
    wanted = mount_id(path)
    # Names of other mounts on the host are bytes in any encoding.
    mounts = (root / "proc/self/mountinfo").read_text(errors="surrogateescape").splitlines()
    entry, = (line for line in mounts if line.split(" ", 1)[0] == wanted)
    mount, _, origin = entry.partition(" - ")
    _, _, device, _, _, options, *_ = mount.split(" ")
    kind, source, super_options = origin.split(" ")
    block, queue = root / "sys/dev/block" / device, None
    if block.exists():
        block = block.resolve()
        disk = block.parent if (block / "partition").is_file() else block
        queue = {name: (disk / "queue" / name).read_text().strip()
                 for name in QUEUE_SETTINGS if (disk / "queue" / name).is_file()}
        # The kernel lists every loaded scheduler and puts the active one in brackets.
        if "scheduler" in queue:
            queue["scheduler"] = re.sub(r".*\[(.+)\].*", r"\1", queue["scheduler"])
    return {"file_system": kind, "mount_options": options, "super_options": super_options, "source": source,
            "queue": queue}


def relation_file(pilot):
    return max((path for path in (pilot / "data/base").rglob("*") if path.is_file()), key=lambda path: path.stat().st_size)


def probe(path, reads, interval):
    """Time single page reads at random offsets that bypass the page cache, one at a time."""
    latencies = []
    buffer = mmap.mmap(-1, PAGE_BYTES)
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECT)
    try:
        pages = os.fstat(descriptor).st_size // PAGE_BYTES
        for _ in range(reads):
            time.sleep(interval)
            offset = random.randrange(pages) * PAGE_BYTES
            started = time.perf_counter_ns()
            os.preadv(descriptor, [buffer], offset)
            latencies.append(time.perf_counter_ns() - started)
    finally:
        os.close(descriptor)
    return latencies


def summarize(latencies):
    ordered = sorted(latencies)
    p50, p99 = (ordered[math.ceil(fraction * len(ordered)) - 1] for fraction in (.5, .99))
    return {"reads": len(ordered), "p50_ns": p50, "p99_ns": p99, "max_ns": ordered[-1],
            "steady": p99 <= STEADY_RATIO * p50 and ordered[-1] <= STEADY_MAX_NS}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("pilot", type=Path)
    parser.add_argument("--reads", type=int, default=2000, help="single reads, 200 a second (default 2000)")
    args = parser.parse_args()
    if args.reads < 100:
        parser.error("a p99 needs at least 100 reads")
    try:
        reads = summarize(probe(relation_file(args.pilot), args.reads, .005))
        described = describe(args.pilot / "data/base")
    except (OSError, ValueError) as error:
        parser.error(f"cannot read the relations of {args.pilot}: {error}")
    print(json.dumps({"fixture_storage": described, "single_reads": reads}, indent=2))
    return 0 if reads["steady"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
