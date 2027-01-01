# How I/O and memory settings affect pg_qi routing and workload performance

**31 December 2026 · Bounded synthetic-workload study**

PostgreSQL, pg_qi and the embedded DuckDB engine share a finite CPU, memory
and I/O budget. The native execution cost matters both when a query stays in
PostgreSQL and when pg_qi evaluates whether another engine has a validated
completion-time advantage. We measured the layers separately and then tested
configuration changes with the actual qualified routing path.

The largest repeatable operational improvement came from increasing the
PostgreSQL `work_mem` setting from 4 MB to 64 MB for this analytical workload.
The median analytical completion time fell from 2.674 s to 1.849 s in the
loaded, native-routing arm. PostgreSQL temporary writes fell from 1,274.7 MiB
per visit to zero. At an identical offered workload, the short-read p99
including client queueing fell from 592.79 ms to 6.05 ms. The server memory peak
increased from 768.3 MiB to 1,207.5 MiB. The benefit in service-time p99 was much
smaller, and the original full qualification's absolute p99 failures remain
open.

The current calibrated 4 MB profile refused delegation when `work_mem` was
changed to 64 MB. A separately calibrated, independently confirmed 64 MB
profile is therefore the recommended next qualification experiment. The
existing correctness, capacity, completion, resource and native fallback
gates apply to that profile.

## 1. Scope and measurement protocol

| Item | Recorded configuration |
|---|---|
| pg_qi measured source | [`d599f79628a24d0926b52c8a5a471f2860d0ae5e`](https://github.com/baremonconsulting/pg_qi/tree/d599f79628a24d0926b52c8a5a471f2860d0ae5e) |
| PostgreSQL | 18.7, assertion-enabled build; JIT unavailable in this build |
| pg_duckdb | v1.2.3 with 49 downstream patches; provider tree `022fb5dfb61d04c8869c0c4e32fb6715bc38b279` |
| Embedded DuckDB | 2.0.1 |
| Hardware envelope | Linux x86_64, AMD EPYC 9V74, four available CPUs, 8 GiB server cgroup, 3 GiB address-space limit per backend |
| Native reference | `work_mem=4MB`, `shared_buffers=128MB`, `io_method=worker`, `io_workers=3`, `effective_io_concurrency=16` |
| Provider reference | 768 MiB configured memory limit; the qualified private instance uses one calling thread, zero additional workers, zero async threads and no temporary files |
| Data | 2.1 million-row analytical heap, deterministic point and range-read fixtures; same frozen inputs as the [PQ-100 integrated qualification](d599f796.md) |

A mixed visit executes 80 point reads, 10 range reads and 10 analytical reads.
The analytical query contains seven `COUNT(DISTINCT ...)` aggregates and
is exercised as both simple SQL and typed Bind. Those two forms matter for
ORMs, dashboards and software that generates SQL. The comparison uses one or
four clients, warm or cooler cache cohorts, and matched request inputs. The
four-client cohort occupies all available backend CPUs. A cooler-cache cohort
is a controlled cache preparation protocol; it is not a guarantee of cold
physical storage.

We distinguished four execution configurations:

- **Stock PostgreSQL** has empty preloads and provides the native control.
- **Loaded native (`off`)** has the provider and pg_qi loaded, with routing
  disabled. Its results capture the cost of the loaded stack against stock.
- **Qualified routing** uses the measured site, actual execution receipts and
  the existing applicability, resource and capacity rules. A native refusal
  can be the correct result.
- **General forced provider** exercises pg_duckdb outside the qualified path.
  It is a provider experiment and has a separate result-parity requirement.

The study retained 19 sealed diagnostic phases, 1,002 visits, 93,796 regular
requests and 296 separate literal `EXPLAIN ANALYZE` witnesses. Native and
qualified requests passed the recorded result, type, SQLSTATE and transaction
checks. The forced-provider phase includes the numeric discrepancies and 40
expected low-memory request errors described below. Two preliminary forced
provider smoke attempts stopped at configuration guards before timed provider
execution. Their prefixes were retained. The corrected guard was verified
before the final matrix.

Configurations, paired block order, request inputs and fixed-arrival offsets
were frozen before their respective measurements. The initial parameter screen
used 12 paired blocks per setting at four clients. The independent fixed-arrival
confirmation held the offered request times constant and measured service time,
queueing and end-to-end latency separately. The one-client qualified parameter
arms use four paired blocks of ten analytical requests. The direct-provider
matrix uses four visits per arm and separate untimed-in-the-main-series engine
witnesses. All reported aggregates were recomputed from retained observations.

## 2. Why the short-read p99 is difficult to attribute

Earlier complete QIB-06 confirmations passed 12 of 13 gates each. Both failed
the 50 µs absolute p99 overhead limit in `4/cool/off`, with increases of
153.160 µs and 162.097 µs. Their increases were within the 20% relative bound.
The original p95 limits are 25 µs and 15%, and both absolute and relative
limits must be satisfied for each percentile. See the [complete qualification
outcomes](d599f796.md).

We repeated paired native controls and decomposed the loaded stack. Each full
control comparison used 1,080 short reads per arm.

| Diagnostic | Stock A p99 (µs) | Stock B p99 (µs) | Difference B − A (µs) |
|---|---:|---:|---:|
| Mixed, initial | 2,947.5 | 2,117.2 | −830.3 |
| Mixed, synchronized measurement | 2,260.1 | 1,974.6 | −285.4 |
| Short reads only | 1,264.1 | 1,123.4 | −140.7 |
| Fixed arrivals | 1,813.4 | 1,934.1 | +120.7 |

These stock/stock differences are large relative to the qualification's
absolute limit. In the synchronized mixed series, the median paired
per-request change against stock A was +6.3 µs for pg_duckdb alone, +14.1 µs
with the observer, +15.9 µs in `off` without a subsequent receipt query and
+8.5 µs in standard `off`. These medians do not reliably explain the tail.

With stage instrumentation in the same four-client cooler-cache cell, stock
p99 was 2,093.3 µs and `off` p99 was 2,471.7 µs (an additional 378.4 µs). In a
separate execution-trace diagnostic, native downstream `ExecutorRun` was the
largest measured interval in ten of the eleven slowest `off` short requests.
The largest measured routing-plus-restore interval among those eleven was
0.882 µs. One request had a large residual outside the observed planner and
executor intervals. The short-only series also contained outliers without
concurrent analytics. This evidence supports investigating native execution,
resource contention and scheduling, while leaving the cause of the absolute
tail gate open. It does not establish a causal pg_qi hook defect or a platform
fault.

## 3. PostgreSQL parameter screen

Each row has its own stock and `off` controls, 12 paired four-client
cooler-cache visits per arm, 120 analytical requests and 1,080 short reads.
Temporary writes are PostgreSQL's bytes per mixed visit. Memory is the
maximum observed server-cgroup peak across the two arms. The reference uses
4 MB work memory and 128 MB shared buffers. Each remaining row changes the
listed setting(s) relative to that reference.

| Configuration | PG temp (MiB) | Analytical p50 stock / off (ms) | Short p99 stock / off (µs) | Max memory (MiB) |
|---|---:|---:|---:|---:|
| Reference | 1,274.7 | 2,736.2 / 2,709.8 | 1,894.8 / 2,137.8 | 756.8 |
| `work_mem=16MB` | 1,273.6 | 2,621.5 / 2,633.5 | 2,279.7 / 1,934.3 | 1,060.5 |
| `work_mem=32MB` | 826.5 | 2,250.9 / 2,253.9 | 1,377.2 / 1,851.3 | 1,478.8 |
| `work_mem=64MB` | 0.0 | 2,052.4 / 2,052.2 | 3,314.5 / 2,654.4 | 1,226.3 |
| `shared_buffers=512MB` | 1,274.7 | 2,701.8 / 2,669.4 | 2,116.7 / 2,531.9 | 830.0 |
| `work_mem=32MB`, `shared_buffers=512MB` | 826.5 | 2,239.7 / 2,242.2 | 2,358.7 / 2,185.5 | 1,553.3 |
| `io_method=sync` | 1,274.7 | 2,727.3 / 2,721.7 | 1,428.9 / 3,326.2 | 721.6 |
| `effective_io_concurrency=64` | 1,274.7 | 2,714.9 / 2,729.1 | 1,853.0 / 2,719.9 | 742.7 |
| `plan_cache_mode=auto` | 1,274.7 | 2,718.5 / 2,723.0 | 1,899.2 / 1,722.6 | 754.3 |
| `plan_cache_mode=force_generic_plan` | 1,274.7 | 2,735.5 / 2,722.7 | 1,979.0 / 1,775.8 | 763.1 |
| `enable_presorted_aggregate=on` | 1,456.8 | 3,519.4 / 3,510.4 | 2,350.2 / 1,990.7 | 871.6 |
| `max_parallel_workers_per_gather=1` | 1,274.7 | 2,711.7 / 2,711.6 | 1,956.7 / 1,821.8 | 753.0 |

The work-memory screen used a prospective selection rule: choose the smallest
candidate with at least 50% less temporary I/O and 10% lower analytical median
in both arms, at most 5% worse short-read median, a server peak below 4 GiB and
verified parity. Only 64 MB satisfied all conditions. At 32 MB, temporary
writes fell by 35.2% and analytical medians by roughly 17–18%. At 64 MB the
sort spill disappeared and analytical medians fell by approximately 24–25%.

The measured heap and indexes totaled 133.3 MiB. Raising shared buffers alone
brought little analytical benefit. Synchronous I/O and greater effective I/O
concurrency changed the observed tails without a consistent direction across
controls, and neither reduced the temporary bytes. Enabling presorted
aggregation increased the temporary writes by 14.3% and made this analytical
shape about 29% slower. PostgreSQL reported zero planned and launched parallel
workers in the parallel-setting experiment, so it establishes no effect of
actual parallel execution. `io_uring` and JIT were unavailable.

The generic-plan arm really used generic plans for its 1,140 prepared
executions per arm. Short-read p50 fell from 205.0/209.3 µs to 153.9/161.3 µs
(stock/`off`) against `auto`. The analytical median changed little. The
qualified generic analytical Bind case is examined separately in section 5.

## 4. Independent fixed-arrival confirmation of 64 MB

A new 72-visit series compared two stock controls and `off` at both 4 and
64 MB. Each arm received and completed the same 1,200 offered requests over
12 paired blocks, with zero dropped requests. The client measured time from
the scheduled arrival to submission, submission to completion, and scheduled
arrival to completion. The queue was bounded to 25 pending requests per
connection.

| Work memory / arm | Analytical p50 (ms) | Short service p95 (µs) | Short service p99 (µs) | Short queue p99 (ms) | Short end-to-end p99 (ms) | Peak (MiB) |
|---|---:|---:|---:|---:|---:|---:|
| 4 MB stock A | 2,652.2 | 1,131.5 | 1,895.8 | 674.8 | 674.93 | 733.4 |
| 4 MB stock B | 2,653.9 | 1,152.6 | 2,673.0 | 541.4 | 541.78 | 770.0 |
| 4 MB off | 2,674.4 | 1,147.1 | 1,991.8 | 592.6 | 592.79 | 768.3 |
| 64 MB stock A | 1,869.7 | 1,216.5 | 2,395.3 | 4.4 | 6.34 | 1,218.9 |
| 64 MB stock B | 1,838.0 | 1,234.1 | 2,186.6 | 3.3 | 4.14 | 1,228.6 |
| 64 MB off | 1,849.4 | 1,225.3 | 1,944.1 | 5.7 | 6.05 | 1,207.5 |

At 64 MB, all three arms eliminated 1,274.7 MiB of temporary writes per visit.
Total CPU time of the four backends fell from about 26 s to 19 s per visit.
In `off`, analytical p50 fell by 30.85% and end-to-end short p99 by 98.98%.
The two stock controls reproduced the large queueing improvement.

Service-time p99 in `off` fell by only 47.7 µs. An exploratory 2,000-resample
paired-block bootstrap gave a difference interval of −920.2 to +640.6 µs.
The 64 MB `off` arm satisfied the original numerical p95/p99 limits against
both its stock controls in this fixed-arrival cell. This single diagnostic
cell cannot satisfy the full QIB-06 protocol. The large queueing reduction is
an operational result with a stronger physical explanation than a claim about
small differences in loaded-stack tail overhead.

## 5. Configuration changes and actual qualified routing

At four occupied CPUs the native path remained in use. Altering general
provider memory (256/512 MiB), temporary-directory size (128 MB), async
threads, execution threads or the PostgreSQL scan worker limit in `off`
left temporary writes at 1,274.7 MiB per mixed visit. Analytical medians
remained around 2.70–2.74 s. These settings cannot improve a scan that is
actually executing its native PostgreSQL plan.

With one client and warm cache, the existing qualified profile produced the
following results for 40 analytical requests per arm.

| Setting | Actual qualified selections / 40 | Native refusal reason | Analytical p50 (ms) |
|---|---:|---|---:|
| Stock | 0 | — | 2,178.9 |
| Current qualified profile | 40 | — | 619.6 |
| `work_mem=16MB` | 0 | `site_scope` | 2,139.4 |
| `shared_buffers=512MB` | 0 | `profile_unknown` | 2,172.5 |
| `duckdb.max_memory=512MiB` | 0 | `profile_unknown` | 2,185.2 |
| `duckdb.max_memory=256MiB` | 0 | `profile_unknown` | 2,185.1 |
| `duckdb.threads=2` | 40 | — | 624.4 |
| `duckdb.async_threads=1` | 40 | — | 622.1 |
| `duckdb.max_workers_per_postgres_scan=1` | 40 | — | 618.1 |
| General temp limit 128 MB | 40 | — | 616.6 |

The reference selected all 20 literal and all 20 typed Bind requests. The
changed work-memory, shared-buffer and provider-memory arms had zero provider
scans. The private qualified engine continued to use its fixed single
calling-thread, zero-extra-worker, no-spill policy in the last four arms.
Thus changing those general settings did not make the private instance use
parallel scans or temporary files.

A subsequent one-client cooler-cache experiment used a matching stock
reference for every tested configuration.

| Configuration | Qualified selections / 40 | Native outcomes | Analytical p50 stock / qualified (ms) |
|---|---:|---|---:|
| Current reference | 35 | 4 `profile_unknown`, 1 `time_completion` | 2,180.8 / 613.2 |
| `io_method=sync` | 36 | 4 `profile_unknown` | 2,182.5 / 607.4 |
| `effective_io_concurrency=64` | 36 | 4 `profile_unknown` | 2,177.8 / 610.7 |
| `force_generic_plan` | 19 | 1 `profile_unknown`, 20 `uncalibrated` | 2,179.9 / 1,781.3 |
| `work_mem=64MB` | 0 | 40 `site_scope` | 1,660.3 / 1,664.9 |

The single completion fallback in the reference executed a certified provider
scan before completing the native plan. All pre-execution refusals had zero
provider scans. The 20 truly generic analytical Bind reads stayed native;
19 of 20 literal reads still delegated. Both I/O variants maintained result
parity, but these I/O settings are not explicit fields in the current runtime
identity. Their limited diagnostic evidence cannot authorize a broader
measured claim.

The 64 MB native reference itself became faster. An independently fitted
profile may consequently authorize fewer or different delegations than the
4 MB profile. Its measured benefit must be evaluated against the improved
native baseline.

## 6. General pg_duckdb and DuckDB settings

This one-client warm-cache experiment forced the general provider outside
pg_qi qualified routing. A critical prerequisite for performance comparison
was exact result parity. The original query included the high-precision
numeric literal `0.99999999999999999999999999999999999999`. Of 156 forced
literal requests, 132 completed with that value returned as `1` despite seven
correct aggregate counts and matching result types. The other 24 encountered
the low-memory error described below. The private qualified path preserved
the exact result in its corresponding successful checks. This is a bounded
observation of this pinned general-provider path.

A separate otherwise matched literal with exactly representable `0.125`
provided the performance comparisons. Of 104 forced literal requests, 88
returned exact rows and types and 16 encountered low-memory errors. All 156
forced-arm typed Bind requests returned matching results; the actual engine
was not independently attested for each Bind. The direct-provider latency
comparisons below therefore use the successful safe literals only. Separate
literal witnesses verified actual nested DuckDB execution profiles (220
successful forced witnesses, 40 low-memory failures).

| General-provider setting | Exact successes / 8 | Analytical p50 for thresholds 385001 / 710001 (ms) | Profile peak buffer (MiB) | Max backend RSS (MiB) |
|---|---:|---:|---:|---:|
| Stock PostgreSQL | 8 | 2,183.1 / 1,787.8 | — | 66.2 |
| 768 MiB, one thread, async 0 | 8 | 637.1 / 547.1 | 20.8 | 128.0 |
| 32 MiB | 8 | 625.3 / 530.4 | 20.8 | 124.1 |
| 16 MiB | 0 | OOM / OOM | — | 117.1 |
| 16 MiB, temp cap 128 MB | 0 | OOM / OOM | — | 117.1 |
| 128 MiB | 8 | 629.1 / 540.8 | 20.8 | 128.1 |
| 256 MiB | 8 | 630.7 / 541.7 | 20.8 | 125.8 |
| 512 MiB | 8 | 633.5 / 527.8 | 20.8 | 124.7 |
| 128 MiB, temp cap 128 MB | 8 | 635.2 / 531.5 | 20.8 | 124.5 |
| `threads=2` | 8 | 634.2 / 529.7 | 22.3 | 130.6 |
| `async_threads=1` | 8 | 631.6 / 524.6 | 20.8 | 128.1 |
| `max_workers_per_postgres_scan=1` | 8 | 420.8 / 348.9 | 20.8 | 128.5 |
| `threads_for_postgres_scan=1` | 8 | 646.9 / 531.7 | 20.8 | 128.4 |
| Scan worker cap 1, batch 1 MB | 8 | 413.9 / 348.6 | 20.8 | 128.4 |

The successful DuckDB profiles showed zero temporary spill. For the memory
limits from 32 to 768 MiB, the exact safe literal used approximately 20.8 MiB
of reported peak buffer memory. At 16 MiB the general engine repeatedly
reported SQLSTATE `XX000` with an out-of-memory allocation of 2 MiB at 15.2 MiB
used. Both tested temporary caps (512 and 128 MB) resulted in the same error.
There was no successful profile for those failed executions. Connections
returned to idle. The substantially larger RSS demonstrates why an engine
memory limit alone cannot define a process or server memory budget.

The additional execution or async thread had little effect on these medians.
The most notable speedup came from the general PostgreSQL scan worker cap of
one: 34–36% against the matching 768 MiB reference. The nested
`PGDUCKDB_POSTGRES_SCAN` operator times fell from 420.5/356.2 to 217.8/188.0 ms.
PostgreSQL recorded zero planned and launched parallel workers. The actual
number of separate provider scan workers was not independently established.
Combining the cap with a 1 MB batch gave similar results. These observations
justify further investigation of the general scan path; its worker policy is
different from the private qualified instance.

## 7. Recommendations

| Component | Recommended action within the tested envelope |
|---|---|
| PostgreSQL `work_mem` | Start a new qualification experiment at 64 MB. For operational tuning use a workload-scoped setting with a concurrency-aware memory budget; PostgreSQL can allocate work memory for multiple operations and processes per query. Check actual spill and end-to-end latency. |
| PostgreSQL shared buffers and I/O | Retain the measured reference while assessing a new profile. Benchmark buffer size, I/O method and concurrency on the actual storage/cache regime before changing the supported envelope. The present screen did not show a stable I/O-parameter advantage. |
| Plan shape and plan cache | Record actual plan class and workers. Test presorted aggregation before enabling it for this shape. Validate the specific literal and Bind profiles independently; preserve native refusal for uncalibrated generic plans. |
| Qualified provider memory | Keep the current fitted 768 MiB limit, one calling thread and no extra workers or spill. Changes to memory and applicable runtime inputs need their own fit and confirmation. |
| General DuckDB memory | Measure real buffer, temporary and RSS peaks. 32 MiB was the lowest successful tested limit for this safe literal; choose headroom for the full workload. The 16 MiB configuration failed despite its temporary-file allowance. |
| General pg_duckdb scans | Investigate the observed cap-of-one scan improvement on other shapes and verify actual engine selection and workers. Independently validate any future change in the private provider. |
| Whole workload | Compare identical offered arrivals as well as service times. Include duplicated stock controls, concurrency and resource peaks, native refusal reasons, actual scans, and full result parity. Keep the existing full-matrix qualification rules. |

Before extending the qualified claim, fit and validate a separate site with
`work_mem=64MB`, preserve the exact scope and identity checks, and run two
complete, prospectively declared QIB-06 confirmations with the original
limits. (Added 1 January 2027: two such confirmations failed on a Standard
HDD, two later ones passed on a memory-backed device with a constant response
time. The [later record](40e29c7a.md) gives their scope.) Explicitly record
the relevant I/O configuration and actual plans.
Continue to enforce the full-occupancy veto, precise result and type checks,
capacity and completion bounds, resource controls and native recovery.

## 8. Reproduction and limitations

The public [measured-site lab](../../tools/phase7/select_site/README.md) and
[QIB-06 comparison protocol](../../tools/phase7/qib06/README.md) describe
building the pinned stack, preparing a fresh site, freezing corpus and
calibration identities, obtaining actual receipts and running stage and full
qualification comparisons. The [stage-diagnostics documentation](../execution-trace.md)
describes the intrinsic execution evidence. Use the measured source revision
above for historical reproduction. The original corpus digest is
`9faa684e0ba798b90fcd23859cef50f4ed5a0ebc8d8cdc9e3373a1a4679ab704`, and the
OLTP fixture SQL digest is
`1caad6d9ed3f367e83c2ee37b57fefbf368f2f805898506adcd879c3aba05c49`.
The aggregate parameter tables and methodology here describe the additional
internal diagnostics; the individual diagnostic observations and repeat
harness are maintained in the private validation record.

For a comparable retest, use the same frozen corpus, configuration changes,
paired orders, repetitions and fixed arrival trace. Verify effective settings,
actual engine and returned values. Record failures and complete new attempts
in separate evidence directories. Compare only matching configuration and
workload identities. A change to the tested stack or environment needs an
explicitly identified new baseline. Weekly internal measurements can track
longitudinal regressions without adding this long-running parameter matrix to
GitHub Actions.

This study uses one synthetic data distribution, one limited CPU and memory
envelope, an assertion-enabled PostgreSQL build and a pinned provider. Other
host activity occurred during part of the measurement window, and the
stock/stock comparisons demonstrate substantial tail variability. Available
instrumentation does not identify all scheduling and client residuals. The
study supports the reported workload-level improvements and bounded routing
observations. The [existing qualified-routing claim boundary](../qualified-claim-boundary.md)
and the recorded QIB-06 failures remain authoritative until a new full
qualification supplies the required evidence.
