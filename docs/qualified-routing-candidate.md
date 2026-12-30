# Operate the remediated qualified-routing candidate

This page covers the integration candidate following the QIB-06 remediation (PQ-83 to PQ-92) and the monitored pilot (PQ-79). The published beta
remains `v0.1.0-beta.1`, and the [public beta pages](public-beta.md) describe that released build. A push, a pull request, a merge or a release of this
candidate needs its own approval. Use the exact commit from the Human Review record of the candidate.

PQ-101 corrects the reference site's statistics-confidence gate. The isolated
measured site uses an independently verified seal for the comparison heap and
refuses unproven freshness with `stats_unconfident`. The previously accepted
measurements identify historical builds and calibration contexts. A new
measured qualification requires the real seal and all applicable
candidate-level qualification gates.

## Supported stack

The PQ-98 development target uses the beta build recipe on Linux x86_64, PostgreSQL 18.7 with assertions,
pg_duckdb 1.2.3 with the pinned 49-patch provider series and the official DuckDB 2.0.1 library. The earlier
accepted 48-patch and released pg_duckdb 1.2.2 qualifications apply to their recorded installations. Each new
development pin requires its own measured acceptance and build-bound calibration. The reference environment
is Ubuntu 24.04 with GCC 13 and Clang 18. The build manifest records the exact revisions, toolchain and
installed binaries. [Dependency pins](../deps/pg_duckdb.env) · [Build scripts](../scripts/beta/)

The [PQ-98 candidate results](qualification-results/22df4f90.md) record successful separate unmonitored
scalar and grouped measured-site qualifications. The complete QIB-06 mixed pilot returned FAIL/PASS, leaving
the mixed-workload acceptance gate failed. The [historical claim boundary](qualified-claim-boundary.md)
continues to govern the previously accepted provider and reference scope.

The measured site must be built and calibrated on those exact binaries. Its calibration uses schema
`pg_qi.select_site.v4` and calibration version 11. A site built for an earlier calibration version cannot authorise delegation. The CI compiles pg_qi and runs the regression, integration and routing
suites on PostgreSQL 16, 17, 18 and 19 with stock pg_duckdb. Those runs check native behaviour and fail-closed
routing. They do not qualify delegation on those majors. [Measured site](../tools/phase7/select_site/README.md)

## Workload conditions

The conditions below describe the historical calibrated workload and the
boundaries for a future qualified calibration. A matching window alone
cannot establish current data/statistics applicability. The current reference
site retains the PostgreSQL plan when this proof is unavailable.

- **Scalar query and protocol.** The original site is calibrated for one analytic query on the synthetic comparison heap. That query
  is seven `count(DISTINCT ...)` aggregates with a numeric literal. It is calibrated in two forms: the simple-protocol
  literal and the custom-plan Bind. Both use text results and materialised delivery. Other queries, generic plans,
  binary output, partial reads and cache states outside the calibrated window stay native.
- **PQ-98 grouped candidate.** A separate ordinary-heap reference has one nullable `smallint` grouping key,
  direct `COUNT` and `SUM` of bounded `smallint` inputs and a typed `bigint` range predicate. The result is
  explicitly ordered by the key with `NULLS FIRST`. Its separate seal and two prospectively declared cost
  regions bind the fitted text-result, materialised simple/custom Bind windows. Complete mixed-pilot
  acceptance remains subject to QIB-06.
- **Sessions.** The site counts every client connection to the server, idle or active, in any database.
  - With one connection, the site covers fresh, reused and reinitialised provider instances.
  - With four connections, it covers fresh and reused instances.
  - Any other count keeps reads native. An extra monitoring, pooler or idle `psql` connection is enough to do that.
  - Delegated reads share one capacity lease. A read that finds the lease taken stays native with reason `capacity`.
  - When the connections occupy every CPU the server may run on, or the backend affinity mask is unavailable or empty,
    reads stay native with reason `capacity` (PQ-91). On the four-vCPU qualification host this applies to four connections,
    so only the one-connection windows delegate there.
- **Server scope.**
  - The server allows at most five connections.
  - Transactions are read-only and the process address-space limit is 3 GiB.
  - Settings must equal the fitted values: `work_mem` (4 MB), `shared_buffers`, `jit` (off),
    `max_parallel_workers_per_gather` (0), `enable_presorted_aggregate` (off), `TimeZone`, the server and client
    encodings and `duckdb.max_memory` (768).
- **Provider settings.**
  - Set `duckdb.threads = 1` and `duckdb.async_threads = 0`.
  - Allow at most 512 MB of DuckDB temporary files.
  - Keep external access and extension autoloading off.
- **Monitoring.** The monitored profile uses the exact outermost stock PostgreSQL 18.7 `pg_stat_statements`
  chain, with independent build-bound calibrations for `track=top/all` and `track_planning=on/off`.
  [Hook and settings contract](production-decision-contract.md#monitored-hook-chain).
- **Benefit margin.** A window is accepted only when the validated provider latency beats the native one by at least
  30 ms plus 5 %, for both first-row and completion time. The held-out pairs must confirm the same saving.
- **Calibration lifetime.** A calibration expires 12 hours after preparation. Independently established
  data/statistics applicability must hold throughout the validity period. Expiry or invalidation makes reads native
  until the site is qualified again.
- **Excluded contexts.** These stay native:
  - read-write transactions, SERIALIZABLE and standbys;
  - unrecognised planner or path hooks, including every monitoring chain outside the exact monitored pilot.

`off` is the default. `shadow` records the decision and keeps one native downstream plan. `qualified` delegates only
with valid evidence for the exact binaries. Missing, stale or incompatible evidence keeps the read native.
[Configuration](configuration.md) · [Receipt and reasons](production-decision-contract.md#receipt-fields-and-reason-codes)

## Claim boundary

The [claim-boundary matrix](qualified-claim-boundary.md) summarises the
qualification conditions, refusal reasons and limits of the integrated
candidate.

- **Analytical benefit.** Any benefit claim applies only to the QIB-06 corpus and its independent holdout on this stack
  and host class. The gates are fixed:
  - Rows, types, SQLSTATE and transaction state match native PostgreSQL in every read.
  - Every read has a routing receipt, and there are zero false accepts.
  - At least half of the 120 warm one-session analytic controls are delegated.
  - The upper paired completion ratio of the analytic reads is below 1, against native PostgreSQL in the same blocks.
  - Short-read p95 and p99 overhead in `off`, `shadow` and `qualified` stays within min(25 µs, 15 %) and
    min(50 µs, 20 %) of stock PostgreSQL in every cell.
  - The memory, spill, cancellation and STOP/restore controls pass.

  The archived pilot at `93af2aab` is the baseline for comparison. The results belong to the Human Review evidence
  of the exact candidate, not to this page.
  [Pilot gate](../tools/phase7/qib06/README.md)
- **OLTP.** TAOBench is an independent check of native writes, result parity, fail-closed routing and overhead on
  synthetic data. Its results are reported separately and support no analytical benefit claim.
  [TAOBench](../scripts/taobench/README.md)
- **No general claim.** There is no claim of benefit for other workloads, hardware, cache states, providers or
  PostgreSQL majors.

## Qualify and stop

Build the candidate with its full commit SHA and run the functional qualification.
Prepare a sealed reference heap using the [measured site](../tools/phase7/select_site/README.md).
Its independent proof is verified under a dedicated relation lock on each
postmaster, before regular clients begin the workload. Keep the existing
measured acceptance criteria. The one-session control requires `engine=duckdb`,
`reason=selected` and positive `provider_scans`.
With independent statistics confidence, the concurrency control requires native
execution with zero scans and `reason=capacity` at CPU saturation or
`reason=profile_unknown` with spare CPUs.

For the monitored candidate, freeze and execute the
[versioned monitored qualification and retest protocol](qualification-retest-protocol.md)
before taking performance samples. Each claimed monitor profile requires a complete
verified attempt under that plan. The QIB-06 pilot within the validity period and
TAOBench replay on the exact candidate retain their respective independent qualification gates.

Qualification starts from a fresh isolated database cluster. Migration of an existing
pg_duckdb 1.2.2 catalog to 1.2.3 and rollback of that catalog require separate
qualification. Retain the prior installation prefix and its matching cluster/catalog
together for recovery.

To stop delegation, follow every step of [Upgrade, STOP and restore](public-beta-rollback.md):

1. Set `pg_qi.routing_mode = off` and verify it.
2. Close or complete any portals and cursors that DuckDB already accepted.
3. Check that the next read runs the native plan.
4. Before routing again, restore the complete stack and its calibration.
