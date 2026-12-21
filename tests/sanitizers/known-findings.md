# Known sanitiser findings

## PostgreSQL indirect calls under UBSan

PostgreSQL 18.7 at `f5c41f6681c910b3f69951bf6fb97c6d74605d25` aborts
during `initdb` when built with Ubuntu Clang 18.1.3 and the UBSan function
check enabled. The bootstrap reaches `hash_search_with_hash_value` in
`src/backend/utils/hash/dynahash.c` through the time-zone setup. UBSan
reports that the call to `string_compare` uses an incompatible function
pointer type. The locally verified original binary had ELF Build ID
`51f59bf946b4c1712939ba44988b987a6a7c124e`.

To reproduce, build that PostgreSQL revision with the undefined-mode flags
from the CI source builder and omit `-fno-sanitize=function`. Run its
`initdb` against a new disposable data directory. The report occurs during
PostgreSQL bootstrap before either extension is loaded.

The buildfarm reported the same failure. The follow-up found more callback
type mismatches and verified the compiler option used here.
[PostgreSQL buildfarm report](https://www.postgresql.org/message-id/6m45hib2ne5yiuxqopaa7y72e2arnc3kvc2mb6wjqpgtfpdo7y%40fcjinyz7gnt3)
· [Upstream follow-up](https://www.postgresql.org/message-id/x2bbwu5hkqie4s7iyi5k7qiipwi2cpkhe6zquwmalt2ptukywf%40sbtmpbfo6zxg)

The undefined build uses `-fno-sanitize=function` as a temporary exception.
PGXS passes the flag to pg_duckdb and pg_qi in that job. The job treats all
other enabled checks as fatal. Remove the exception once a later PostgreSQL
pin passes bootstrap and the instrumented suite with function checking enabled.

## pg_duckdb scan query text under ASan

The upstream correction is included in the current pg_duckdb 1.2.3 pin.
The record below describes the earlier 1.2.2 build and its historical
sanitiser coverage limitation.

Finding ID: `pg-duckdb-scan-query-text`.

pg_duckdb 1.2.2 at `4e921ffbe4a16b3caec6cf24ca0151fa9d88032d` leaves the
query text of its nested PostgreSQL table scan dangling. In
`src/scan/postgres_scan.cpp`, the `PostgresScanGlobalState` constructor calls
`Init(scan_query.str().c_str(), count_tuples_only)`. The temporary string is
destroyed at the end of that statement, but `CreateQueryDesc` keeps the
pointer as the scan's `sourceText`. A hook that reads the text when the scan
ends reads freed memory. The line is unchanged on pg_duckdb `main` as of
27 November 2026.

AddressSanitizer reports a heap use after free when `auto_explain` logs that
scan. `EXPLAIN ANALYZE` runs the DuckDB query from `ExplainNode` after
`ExecutorRun` has returned, so `auto_explain` treats the nested scan as a
top-level statement. Its `ExecutorEnd` hook then passes the freed text to
`escape_json`. Ordinary queries run the scan inside `ExecutorRun`, where
`auto_explain` does not log nested statements by default. pg_qi reads the
text only in `ExecutorStart`, while the string still exists.

In `qualified` mode, pg_qi's `ExecutorRun` hook materialises a delegated read
before it calls the next hook, so an `auto_explain` loaded before pg_qi also
logs that scan as a top-level statement. The provider branch that the mode
uses copies the text into the scan's query descriptor
(`src/scan/postgres_table_reader.cpp`), and the qualified suite runs a
delegated read with `auto_explain` logging every statement. The beta verifier
uses the patched provider for this case. The finding remains for the pinned
stock pg_duckdb.

The CI run used PostgreSQL 18.7 at `f5c41f6681c910b3f69951bf6fb97c6d74605d25`,
DuckDB at `8d78114e90a53823803660bf821f6073ac87da8c` and pg_duckdb, all built
with AddressSanitizer by Ubuntu Clang 18.1.3 on runner image
`ubuntu24 20261122.23.1`.
[CI job](https://github.com/baremonconsulting/pg_qi/actions/runs/46044383352/job/140659844483)

It reproduces with only `pg_duckdb` preloaded. Run this in one session
against that build:

```sql
CREATE EXTENSION pg_duckdb;
CREATE TABLE t (grp int, buyer int);
INSERT INTO t VALUES (1, 1), (1, 1), (1, 2), (2, 3);
LOAD 'auto_explain';
SET auto_explain.log_min_duration = 0;
SET auto_explain.log_format = json;
SET duckdb.force_execution = true;
EXPLAIN (ANALYZE, FORMAT JSON) SELECT grp, count(DISTINCT buyer) FROM t GROUP BY grp;
```

The same `EXPLAIN ANALYZE` without `auto_explain` produces no report. In
pg_qi, the `explain_analyze` case of `tests/explain_guard/verify.sh` reaches
the same read.

Upstream fixed [duckdb/pg_duckdb#1150](https://github.com/duckdb/pg_duckdb/issues/1150)
on its main branch in [PR #1153](https://github.com/duckdb/pg_duckdb/pull/1153)
on 30 November 2026. The stock 1.2.2 pin predates the fix.

The earlier address job used a scoped exclusion for one explain-guard case.
The current 1.2.3 workflow removes that exclusion, so both sanitiser modes
and ordinary CI run the complete explain-guard suite.

## Patched provider qualification

The public beta source `de2a4628af066f1880003db83f8fe27b88680c88`
passed both patched sanitiser modes on Azure on PostgreSQL 18.7 and Clang
18.1.3. Its provider tree was `5337861dfac2c41db9d84de65d3abb982b34405a`.
The runs rebuilt pg_qi for the release and verified the reused dependency
pins, component checksums and effective instrumentation.
[Beta.1 qualification evidence](../../docs/public-beta-evidence.md)

An earlier qualification on 2 December also passed both modes. Its source export was pg_qi
`ce20fe1949332d92883067e6746f907222363291` with provider tree
`01ae617e26635345c06687f9406b41a3877a5e4a` and DuckDB source
`8d78114e90a53823803660bf821f6073ac87da8c`. Both runs recorded component
checksums and sanitiser imports and finished without a sanitiser report.

| Mode | Verified instrumentation | Coverage limits |
|---|---|---|
| ASan | PostgreSQL, pg_qi, pg_duckdb, `auto_explain` and DuckDB built from source | The recipe defaults disable leak and stack use-after-return checks |
| UBSan | PostgreSQL, pg_qi, pg_duckdb and `auto_explain` | DuckDB uses the pinned prebuilt library. PostgreSQL and the extensions disable the function and vptr checks |

The qualifier applies the recorded sanitiser options before running
`pg_config` during preflight.

With `auto_explain` preloaded before pg_duckdb and pg_qi, both modes logged
the provider scan for a materialised read with `engine=duckdb` and
`provider_scans=1`. The row-locking control ran on PostgreSQL with
`reason=side_effects`. The functional qualification covers the patched
provider in this configuration. The hosted stock-provider jobs and their
sqlsmith observation window are tracked separately.
[Beta build](../../scripts/beta/build.sh) · [Qualifier](../../scripts/beta/qualify.sh) · [Stock Sanitizers workflow](../../.github/workflows/sanitizers.yml)
