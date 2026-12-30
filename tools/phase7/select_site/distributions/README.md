# Distribution and calibration applicability experiment (PQ-106)

This lab checks whether a calibrated structural workload region can be reused for a different distribution. It uses the pinned qualified provider, the ordinary measured-site calibration, and disposable copies of its synthetic database. The routing contract, official qualification thresholds and canonical comparison heap remain unchanged.

## Run

On a quiet Linux qualification host, with enough space for several stopped copies of the reference database, build the exact release source using [the beta build](../../../../scripts/beta/build.sh). Record the source commit, the build manifest, installed binary checksums, available CPU affinity, and host load. Prepare an unmonitored reference attempt and run its ordinary qualification. For example, from the repository root, with `build`, `revision` and `work` set to the absolute paths and exact revision used for the beta build:

```sh
export PG_DUCKDB_CC=clang-18 PG_DUCKDB_CXX=clang++-18
attempt=$(bash tools/phase7/select_site/prepare.sh \
    "$build/prefix" "$build/upstream/pg_duckdb-18" "$work")
bash "$attempt/run-all.sh"
bash tools/phase7/select_site/distributions/run.sh "$attempt" "$work/distributions"
```

The second command requires an independently confirmed canonical fit and a stopped canonical database. Retain the complete outcome of the ordinary qualification, including a failed resource or short-read gate. The experiment creates a new directory and copies only its private benchmark database. All writes, including the reload of a table, are confined to these new copies. The original heap is hashed before and after the experiment. No production table is used, and no existing attempt is overwritten. The site expiry, compiler, binary checksums, fit and confirmation rules are unchanged. Keep every attempt and its phase ledger.

## Fixed experiment

Every relation has 2,100,000 unique sequential ids and the same declared layout, `bigint` plus seven `smallint` columns. The actual row widths, main/total relation bytes, TOAST, planner statistics, selectivity and projected datum bytes are observed. The tables are loaded, independently checked against their deterministic values and analysed before a site is started.

| Relation | Distribution |
| --- | --- |
| `comparison_heap` | Original reference with seven high-NDV hash-derived keys |
| `comparison_equal` | Same logical rows, a different relation identity and freshly analysed statistics |
| `comparison_low` | Periodic keys with 16, 32, 64, 128, 256, 512 and 1,024 possible values |
| `comparison_skew` | A common zero in each key for 95% of rows, original values for every twentieth id |
| `comparison_null` | The skewed rows, with `aa` NULL in one of each four 20-row cycles, including a quarter of the rare rows |

The original query is the seven `count(DISTINCT ...)` aggregate plus its numeric column. There is one output group and the result is materialised. The experiment concerns this qualified SELECT surface. It supplies no evidence for grouped SELECTs, arbitrary mutable workloads, or other sites.

The first control uses the exact original fitted module with the reference and the four other relations in a stopped copy of its database. It records both actual structural axes and all numerical/categorical comparisons with the corresponding fresh, one-session canonical window. A native refusal with `stats_unconfident` and zero scans even when all axes match demonstrates the protection. A refusal before a candidate workload is available is a separate outcome. The primary cross-relation control is inconclusive unless both SQL forms show real matching confidence refusals on the identity-only clone and at least one changed distribution. The drift and new-seal/old-fit controls each require matching refusals in both forms. A further control reloads the original table with low-NDV values on a disposable copy, preserving its OID and recording the changed physical file, independently checked data and fresh statistics. The old module must keep its seal unavailable. A module independently bound to the new genuine seal but using the original fitted windows must also refuse. There is a final canonical positive control after the alternatives.

For each of the three changed distributions, the lab prepares its own exact logical proof, catalogue fingerprint and stopped main-fork hash. The current measured-site source is compiled with that experimental binding. The ordinary training/validation input values, seeds, repetition counts, held-out fit tests and independent confirmation are used without adjustment. All fit failures remain in the phase ledger; no window from an unsuccessful fit is installed. A separate diagnostic resource sample uses the new fitted profile only if its independent confirmation succeeds, otherwise the collecting module. The collecting window's time budget and synthetic margin evidence are retained unchanged. Its actual engine runs are diagnostic observations, with no measured benefit claim. Successful independent fits also run the existing runtime and point-read checks, with their original criteria. Such a diagnostic fit has its own data seal and cannot be substituted for the canonical fit.

## Evidence and interpretation

For the explicit paired controls and resource samples, each table, SQL form and held-out threshold (385001 and 710001) has eight pairs, on fresh backends, with seeded block and lane order, one client, the standard settings and the named relation's file warmed before each request. The literal is a simple Query; the typed Bind uses bigint binary input, numeric text input, custom planning and text output. Bind Parse and statement Describe are separate from the timed request. The timed Bind request also describes the actual portal in both lanes, with identical protocol overhead. The independent standard fit uses its original unchanged protocol. The lane settings are fixed before sampling. The same protocol receives the actual result and ReadyForQuery; the row values, result metadata, SQLSTATE, command completion, current engine decision, stage timings, seal, resource observations and all 22 workload axes are retained. The logical proof, distribution scans and native EXPLAIN ANALYZE witness run outside the timed requests and the router's hot path.

- `physical.json` retains physical identity, width, TOAST, exact row and distinct-value counts, per-column NULL and non-NULL duplicate counts, the actual selected fraction, native plans, input datum bytes and native result datum bytes.
- `requests.jsonl` retains each completed request as it finishes, including protocol error responses. `samples.jsonl` retains paired requests, actual decision receipts, all observed axes and individual out-of-window values. `report.json` distinguishes actual selected scans from native refusals and missing workloads.
- The latency includes proposal, execution/conversion, result delivery and ReadyForQuery. Bind Parse is also reported separately and added to completion. The resource sample retains whole-backend Linux peak RSS/address-space and read/write counters immediately before/after each request, and the declared memory/spill and estimated result bytes from actual receipts. DataRow payload and wire bytes measure the materialised result delivered to the client. A workload's `result_bytes` axis is a planner estimate, and `source_bytes` is based on relation storage; these do not measure actual DuckDB allocator bytes or physical I/O. No extra data scan was added to routing.
- Empirical p50/p95/p99/max and paired saving counts use the existing 30 ms + 5% benefit margin. Small-cell tail percentiles are descriptive, with p95/p99 equal or close to the observed maximum. Between-distribution absolute times can vary with host conditions; native/provider pairs within a distribution and the final reference anchor are the primary observations. The standard fit keeps its independent coverage and margin tests. `variant-outcomes.tsv` distinguishes collection, fit, confirmation, runtime gates, point reads and resource samples. A failed performance fit is evidence about that attempt, with no portable benefit claim. Complete performance failures have a distinct status from invalid or incomplete samples and failed runtime gates. The latter prevent a successful experiment exit. Collecting refusals are separate from actual selected timings; an engine mixture is never reported as DuckDB latency.

Only an actual selected scan under independently validated fitted windows counts as a qualified instance. The measured-site binding prevents using the canonical windows for other data; this experiment tests that condition. If the measured region admits an unsafe or insufficiently supported cross-distribution route, retain the receipt and reproduce the discrepancy before modifying the contract. The experiment does not authorize wider regions.
