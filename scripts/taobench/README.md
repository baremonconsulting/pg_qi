# TAOBench on PostgreSQL for pg_qi

The port builds the pinned TAOBench YugabyteDB/YSQL adapter with libpqxx 7.x.
It keeps the original generated graph, 150-character payloads, transactions and
named prepared reads. The paired workload also executes the original object
and edge point reads with explicitly typed SQL literals. Inserts, updates,
deletes and the key-pool scanner keep their original parameter mode.

Profile A comes from Meta's archived profile release. The archive's O file
is identical to A at the pinned revision. Profile O uses the distinct
read-heavy file in the pinned TAOBench source tree. A labels some edge reads
as range or count operations. The upstream generator maps them to its
composite-key point-read implementation. [TAOBench source](https://github.com/audreyccheng/taobench)
· [Profile release](https://github.com/facebookresearch/taobench-data)
· [PVLDB paper](https://www.vldb.org/pvldb/vol15/p1965-cheng.pdf)

The patch retains the upstream source notices and CC0-1.0 license. The
archived A profile is CC-BY-4.0. The separately authored pg_qi harness uses
Apache-2.0, retained for this harness independently of the AGPL-3.0-only
core. [Retained Apache licence](../../LICENSES/Apache-2.0.txt)
· [CC0-1.0 text](../../LICENSES/CC0-1.0.txt)
· [CC-BY-4.0 text](../../LICENSES/CC-BY-4.0.txt). [Code license](https://github.com/audreyccheng/taobench/blob/a122cfd7a634fe0c99a1a57736d52517481d2501/LICENSE)
· [Profile license](https://github.com/facebookresearch/taobench-data/blob/f77b832efb7d2d0444a4f8bfec8c819afcb06f3e/LICENSE)

## Build and smoke

On a Linux lab host, use a C++17 compiler, CMake, Git, Python 3, GNU time,
libpq's development files and compatible libpqxx 7.x headers and library.
The Azure build uses GNU C++ 13.3, CMake 3.28 and libpqxx 7.8.1.
Point PG_CONFIG at the PostgreSQL 18 installation with pg_duckdb and
production pg_qi installed. The driver reports a rejected XML sample when
that PostgreSQL binary lacks libxml.
Supply the library paths for the client dependencies if
they are staged in private prefixes.

```bash
export PG_CONFIG=/path/to/postgresql/18/bin/pg_config
bash scripts/taobench/build.sh /path/to/new-taobench-build
bash scripts/taobench/run.sh /path/to/new-taobench-build /path/to/new-smoke a \
    10000 1 2000 100 1 smoke
```

The runner accepts a build workspace, a new results directory, profile
a or o, edge count, worker count, measured requests per worker, warmup
requests per worker, number of rounds and mode smoke or timed. It initializes
a private Unix-socket cluster, loads the graph and validates the counts and
key pool. Each arm starts from a fresh clone. The runner stops its server
on exit and keeps the baseline data, logs, trace and receipts in the
results directory. Use a filesystem with room for the graph, one additional
clone, WAL and retained evidence.

Smoke runs literal and named prepared reads on stock PostgreSQL and on pg_qi
in `off`, `shadow`, and `qualified`. All arms use the same PostgreSQL
binary and restore the same synthetic database. The mapped libraries
verify that the stock arm uses PostgreSQL alone. The qualified arm tests
native fallback for point reads outside measured-site grants.

Run one smoke for profile A and another for profile O. The verifier compares
per-worker ordered outcomes, typed read bytes and NULLs, and final object and
edge digests. The probes cover standalone and grouped requests, custom and
reused generic plans, and text and binary wire metadata. A mixed transaction
checks native writes, a duplicate-key error, the aborted transaction state,
rollback to a savepoint, and session recovery. Smoke also runs the upstream
duration-based driver with its named SQL. Its zero-settling option omits idle
waits outside the measured window.

## Timed comparison

```bash
bash scripts/taobench/run.sh /path/to/taobench-build /path/to/new-pilot-1 a 250000 1 10000 1000 8 timed
bash scripts/taobench/run.sh /path/to/taobench-build /path/to/new-pilot-4 a 250000 4 10000 1000 8 timed
```

Use the pilot's load time, sizes and throughput to select the edge and request
counts. Each worker consumes the recorded prefix before the measured suffix.
The trace includes the generated timestamps and write values and its hash is
checked before each arm. The stock and pg_qi arms report matching file-residency
preconditions and use the same warmup. The server and client share the lab host.
Eight rounds rotate every arm through each position once.

`runs.tsv` and `summary.tsv` record throughput and p50, p95 and p99 latency of
successful requests. A grouped transaction counts once. The per-arm metrics
include misses and adapter errors. `plan-cache.tsv` records prepared types and
the custom and generic plan counts after timing. Literal replays leave the
prepared execution counters at zero. Compare each mode to stock within the
same SQL form. `paired-deltas.tsv` reports median absolute and relative changes
and a bootstrap interval across complete rounds. With few rounds, the interval
is descriptive.

The audited replay records V3 planning observations and V1 execution evidence
before and after each actual read on the same connection. It uses the execution
stage run number and any receipt sequence to establish freshness. The audited
probe checks cached generic reuse against the named statement counters.
DuckDB execution requires a matching V1 receipt and a positive provider scan
count. Missing or incompatible evidence fails the audit.

The timed replay measures the workload alone. Its matching serial replay
uses the same trace and base data, with requests in deterministic worker order,
and requires exact outcome and digest parity. The concurrent arm retains actual
outcomes, contention counts and final digests. Different schedules can change
the final write order. Process high-water memory, client and backend CPU,
PostgreSQL spill counters, server logs, and executable and library hashes
accompany the timings. `TAOBENCH_PLATFORM_SHA256` can verify an expected
installation manifest.

The type suite discovers the PostgreSQL catalog types and compares
text-format Bind with typed literals, including type metadata, NULLs, raw
field bytes, SQLSTATE and misses. Reports retain pseudo-types, rejected inputs
and cases without a non-NULL sample. Constraint controls cover NOT NULL and
CHECK domains. These are PostgreSQL compatibility results for the tested
stack. Use the independent analytical QIB-06 corpus for routing benefit.

## Replay a frozen candidate

On Azure, use a pristine checkout at the reviewed commit and new paths
for the build and results. Run the exact PostgreSQL stack builder, and pass
its installation manifest to every TAOBench invocation.

```bash
repo=/path/to/frozen-pg_qi
stack=/path/to/new-stack
results=/path/to/results
revision=$(git -C "$repo" rev-parse HEAD)
mkdir -p "$results"
bash "$repo/scripts/beta/build.sh" "$stack" "$revision"
export PG_CONFIG="$stack/prefix/bin/pg_config"
bash "$repo/scripts/taobench/build.sh" "$results/driver"
(
    cd "$stack"
    export TAOBENCH_PLATFORM_SHA256="$stack/install.sha256"
    bash "$repo/scripts/taobench/run.sh" "$results/driver" "$results/smoke-a" a 10000 1 2000 100 1 smoke
    bash "$repo/scripts/taobench/run.sh" "$results/driver" "$results/smoke-o" o 10000 1 2000 100 1 smoke
    bash "$repo/scripts/taobench/run.sh" "$results/driver" "$results/timed-1" a 250000 1 10000 1000 8 timed
    bash "$repo/scripts/taobench/run.sh" "$results/driver" "$results/timed-4" a 250000 4 10000 1000 8 timed
)
```

Keep the stack's source manifest, the driver build identity, and each
replay's log and output directory. Review the stock comparisons by SQL
form and report the serial parity, live routing, contention and measured
latency for each worker count.

Related work items are PQ-62 and PQ-85.
