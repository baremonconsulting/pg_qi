# Production compatibility CI

The stock-provider compatibility job verifies unified `shadow` and qualified
native refusal against PostgreSQL 16.16, 17.12, 18.7, and 19.0. Each matrix leg builds the
corresponding PostgreSQL release from a pinned upstream commit and records the
provider, pg_qi, pg_duckdb, DuckDB source, and resolved `libduckdb.so`
identities in a validated manifest.
The installed `postgres`, `pg_duckdb.so`, and `libduckdb.so` hashes must equal
their corresponding pinned-source build outputs; recording unrelated source
and binary identities is rejected.

The job builds pg_qi with `PG_QI_TESTING=0`. It rejects a mismatch between the
built and installed libraries, test-only strings or exported symbols, and
test-only pg_qi files in the PostgreSQL installation. The external hook fixture
is test infrastructure and is not part of the pg_qi production artefact. CI
removes it after the probes and repeats the production-boundary check before
retaining final evidence.

## Required qualification checks

The Qualified beta workflow exports the exact workflow SHA and builds
PostgreSQL 18.7, the patched provider and pg_qi into a private prefix.
It checks the source, dependencies, installed binaries and extension
installation. The `Qualified beta` producer runs the functional suites
and the uninstrumented measured-site sequence on every pull request,
main push and manual dispatch, then exercises the fitted site's generated
correctness cases. Pull requests qualify GitHub's generated merge commit.
The producer retains its source archive, stage results and raw evidence
as `qualified-beta-<SHA>-<attempt>`.

Protected main requires the ordinary compatibility and sanitizer checks,
`Qualified beta`, and the following separately named checks.

| Required check | Evidence behind PASS |
| --- | --- |
| `Qualified functional safety` | Exact build and functional suite outcomes, including the selected and refused routes on the synthetic collecting fixtures, statistics-confidence checks and PGSS hook fixtures. |
| `Measured qualification` | The same exact uninstrumented build's complete measured phase ledger, verified data seal, reconstructed fit and held-out confirmation, runtime gates, replacement and point-read limits. |
| `Generated qualified SELECT differential` | The fitted site's actual generated qualified executions and refusal controls, with PostgreSQL parity, current execution receipts and provider scan notices. |
| `Generated SELECT corpus (native, forced and shadow)` | PQ-94's separate three-arm generated synthetic differential corpus and worker controls. |

The first three named checks download the current producer's artefact and
verify the exact workflow SHA, run identity, archive and retained file
checksums. `Measured qualification` requires PASS for the complete real
measurement; the functional gate can report its own result when later
measurement fails. `NOT_RUN`, a missing or failed measurement phase, or
unavailable evidence cannot pass the measured or qualified differential
checks. The qualified differential check also recomputes the generated
corpus verdict. The [measured qualification and retest protocol](qualification-retest-protocol.md)
remains the separate authority for the monitored candidate-level claims.

The pre-merge policy covers every PR, including router, provider,
calibration, build, test and workflow changes. This also covers docs-only
PRs because the fitted-site differential uses the same exact build and
source identity. No path filter or successful functional-only lane can
skip measurement. Required checks are bound to GitHub Actions in the
protected-main rules, with the current-head requirement enabled.
Infrastructure failures leave the affected evidence unqualified. The
repository owner may explicitly approve another attempt after an identified
infrastructure problem, with the prior outcome and new run retained. Any
exception to the merge policy also needs the repository owner's explicit,
recorded decision for the exact revision and scope. No automatic exception
produces a passing qualification or changes branch protection.

Use a completed measurement at the release SHA from a main push or manual
run for public timing claims. The stock-provider negative control remains
part of ordinary compatibility CI.
[Qualified beta workflow](../.github/workflows/qualified-beta.yml) · [Gate verifier](../scripts/beta/evidence.py) · [Reproduce the qualification](public-beta.md)

## Upstream provider compatibility canary

The [Provider compatibility canary](../.github/workflows/provider-compatibility-canary.yml)
runs every Monday at 03:17 UTC and by manual dispatch, with independent release
and main jobs bounded to 120 minutes each. The 100-minute probe step leaves
time to retain the stage report and diagnostics after an interruption. It resolves a stable release tag
(numeric major/minor/patch, peeling an annotated tag) or the current main SHA,
then freezes that reference and the DuckDB submodule commit. The
[patch inventory](../providers/pg_duckdb/patch-inventory.md) explains the
current downstream series and the first general-purpose patch.

Each job uses a new, private PostgreSQL 18.7 installation and a production
pg_qi build. PostgreSQL and the provider use Clang 18. Stock and patched provider
builds have separate installation prefixes. The canary records installed and running binary hashes, verifies
stock native fallback, applies the downstream patches in order and checks
the copied provider interface. Successfully patched builds also exercise the
SELECT carrier, provider, qualified synthetic fixtures and PGSS hook suites.
The first failed patch, its diagnostic log and the successfully applied prefix
are retained. Stock testing continues after a patch conflict, and the overall
job fails. Patched build and functional stages require successful application.

From a clean committed source checkout on Linux x86_64, with the build
dependencies and Clang 18 installed, use new short private output directories:

```sh
python3 -m tools.phase7.provider_canary --channel release --output /tmp/qi-canary-release-new
python3 -m tools.phase7.provider_canary --channel main --output /tmp/qi-canary-main-new
```

Add `--expected-upstream-sha` with the full audited commit to detect movement
of a reference between review and execution. For an explicit comparison of
the separate general-purpose patch, add `--verify-upstream-ready`. This runs
the same upstream error regression on both stock variants and compares its
output. Optional `--sanitizer address` instruments PostgreSQL, pg_qi,
the provider and DuckDB; `--sanitizer undefined` instruments PostgreSQL,
pg_qi and the provider, with the engine's uninstrumented binary scope recorded.
Use separate new output directories for instrumented runs. Sanitizer runs may
require a longer build window and additional disk space. The address-sanitized
PGSS probe exercises native no-site accounting; the separate qualified suite
retains its synthetic positive and negative controls.

The `evidence/report.json` report lists source and tree identities, every patch
checksum and application outcome, per-stage status, installed hashes,
instrumentation scope and checksums of the retained evidence. Scheduled job
artefacts also include the raw diagnostics. The canary records
`measured_qualification=NOT_RUN`. The existing required compatibility and
measured qualification checks govern merging and accepting a new pin.

## Non-interference gates

Identical, isolated `off` and `shadow` sessions exercise ordered rows,
aggregates, NULL and duplicate values, custom and generic prepared statements,
plan output, runtime and planning errors, statement cancellation, savepoint
recovery, and PL/pgSQL exception recovery. Ordered results, row counts, plans,
command tags and SQLSTATEs must be byte-identical; the unordered duplicate-row
case is compared as a multiset. The V3 snapshot verifies that both shadow
lanes observed the same attributable event without requesting delegation.

The hook-chain fixture also runs guarded SPI from a downstream `ExecutorRun`
hook. It verifies hook chaining, nested execution, balanced cleanup after
errors and cancellation, and the usability of the next statement.

## Inspect the plan in a separate transaction

On the tested pg_duckdb builds, a plan-only `EXPLAIN` of a DuckDB plan calls
`ExecutorStart` and skips `ExecutorFinish`. The provider's executor nesting
level stays raised until the transaction ends, so later eligible queries fall
back to PostgreSQL even with `duckdb.force_execution` enabled.

Run the plan inspection between `BEGIN` and `ROLLBACK`, then execute the
measured query in a new transaction. For a query that reads a PostgreSQL table
through DuckDB, set `duckdb.log_pg_explain = on` with `SET LOCAL` and capture the
`(PGDuckDB/PostgresTableReader)` notice from that execution. In the same
session, `SHOW pg_qi.decision_snapshot` with `force=external` and `engine=unknown`
flags an externally forced query with no verified DuckDB scan. Use the
execution evidence to confirm the route.

## Performance gate

The production benchmark records `off`, `shadow` and `qualified` after warmup
with the stock provider. CI retains 500 raw samples per mode, the qualified
receipt for PostgreSQL execution and the shadow plan count. The p50 and p95
engineering guard allows `shadow <= 4 × off + 200 microseconds`. CI keeps p99
for review. The validator recomputes the summary from the raw rows and keeps
read support for earlier versioned benchmark evidence.

The probe exercises SELECT observation with a P0 `unsupported_shape`
result. The measured-site qualified workflow supplies separate evidence for
actual provider performance with matching calibration.
[Qualified beta workflow](../.github/workflows/qualified-beta.yml)

## Differential evidence

The dedicated `tests/phase7/run-differential-integration.sh` suite compares
native execution in `off`, isolated external provider execution in `off`,
and passive observation in `shadow`. It binds the execution witness to the
snapshot, engine, typed result metadata and result stream. Current
acquisition writes version 3 manifests and receipts using V3 shadow
evidence. The offline oracle preserves older receipts with their historical
mode and provenance.
[Differential runner](../tools/phase7/run_differential.py) · [Historical design](phase7/PQ7-4-differential-oracle.md)

The production matrix rejects any production scenario recorded as `NOT_RUN`; a local exploratory
run may retain that state only when the caller has not enabled the strict
`PG_QI_REJECT_NOT_RUN=1` gate.

## Generated differential corpus

The [required three-arm workflow](../.github/workflows/generated-differential.yml)
runs PQ-94 on the pinned PostgreSQL 18.7 and patched-provider stack. It uses
the existing three-arm oracle with native and shadow PostgreSQL execution and
externally forced DuckDB execution. The isolated witness must identify the
engine actually used by each arm, and the arms must import the same snapshot.
The test driver checks the effective provider worker setting on each connection
and records the transaction state before execution, after execution and after
rollback. The provider scan notices record actual launched workers.

The generator covers bounded ordinary heap tables, joins, aggregates including
DISTINCT, grouping, unordered bags and deterministic ORDER BY with LIMIT. Its
typed inputs include integer and character values, booleans, temporal values,
numeric, UUID and JSON, with duplicate, NULL and boundary values in the fixtures.
Result comparison retains the existing oracle's supported descriptors; other
attested input types are exercised through predicates and projections returning
supported result types. This is synthetic differential evidence. The measured
site's [claim boundary](qualified-claim-boundary.md) governs qualified routing.

The NULL Bind is used in a typed column comparison. A directly projected NULL
parameter was declined by the external-force path with an UNKNOWN type during
development. Its oracle verdict was INCONCLUSIVE, and the positive corpus
requires actual provider execution of the typed comparison.

Use the private installation and manifest produced by the beta build recipe.
The test harness builds its own production pg_qi and separate execution witness
and starts a new socket-only cluster. For example, from the exact source tree:

```sh
export PG_CONFIG=/path/to/beta-build/prefix/bin/pg_config
export PQ94_PROVIDER_MANIFEST=/path/to/beta-build/manifest.txt
export PG_QI_BUILD_ID=$(git rev-parse HEAD)
bash tests/phase7/run-differential-integration.sh 18 /tmp/pgqi-generated-new generated --random-seed
```

The three fixed seeds are 94, 20261218 and 20261226. The optional random seed
is retained before acquisition with the generated SQL, bindings, fixture digests
and build identities. Each seed runs with provider workers set to two and zero.
The parallel-scan control must show the requested execution mode. A sustained
`ParallelFinish` wait from a matching backend and query triggers the watchdog;
the driver and outer case also have bounded deadlines. The evidence includes
the oracle receipts, provider notices and watchdog log. Each generated positive
SELECT requires a complete three-arm PASS. Declines, incomplete execution,
matching unexpected errors and divergences fail the job.

Replay a retained case with its seed and worker setting in another new lab:

```sh
bash tests/phase7/run-differential-integration.sh 18 /tmp/pgqi-replay-new generated \
  --seed 94 --workers 2 --case parallel-scan
```

On a failure the runner retains the original acquisition and replays the case
from its seed. A bounded fixture reduction keeps only smaller inputs that
reproduce the same confirmed failure. The regression artefact records the
retained fixture sizes, SQL, bindings, build and each attempt. The workflow
reports its real outcome and uploads the evidence.

### Generated cases on the fitted site

The measured producer extends the broad PQ-94 corpus using the same fixed
seeds to generate three range thresholds inside the fitted reference
workload, distinct from its training, validation and confirmation inputs.
Each threshold exercises the seven `count(DISTINCT ...)` aggregates and
numeric projection through simple SQL and typed custom Bind. Three distinct
numeric values retain the calibrated 38-digit scale and magnitude. The
aggregate counts saturate over this part of the fixture, so the scan notice
must prove the exact generated range predicate and text results must contain
the requested numeric value. Separate
native and qualified lanes use the same guarded immutable heap, one client,
the exact fitted binaries, text output and the calibrated settings. Every
positive case requires a current V1 receipt with all three gates passing,
the matching fitted profile and one provider scan, plus an independent
PostgresTableReader notice from that execution. Rows (including their exact
wire values), column names, type OIDs, typmods, formats, SQLSTATE, command
completion and transaction state must match. Generic and binary Bind and
read-write controls must stay native with zero provider scans. A malformed
numeric Bind must produce PostgreSQL's `22P02` and the session must recover.
No observed delegation or any missing positive case fails the check.

After an ordinary uninstrumented qualification has passed, run the generated
site control once on its stopped measurement directory:

```sh
measured=$(cat "$work/qualification/measurement-directory.txt")
bash tools/phase7/select_site/check-generated.sh "$measured" "$PG_QI_BETA_REVISION"
```

The artefact retains `measurement/qualified-generated/corpus.json`,
`cases.jsonl`, the case receipts and notices, and `report.json` with counts
by form, engine and refusal reason. `check-ci --gate differential` replays
these observations against the retained calibration and exact revision.
This proves the covered range/aggregate workload within the existing
[qualified claim boundary](qualified-claim-boundary.md); the broader PQ-94
corpus provides complementary native/forced/shadow coverage for joins,
grouping, order/limit and other types.

SQLsmith continues to cover parser/planner hooks, stability, classification
and refusal on its generated workloads. Its harness preloads pg_duckdb and
pg_qi without a measured calibration site. Count an actual accepted delegated
case only with a matching execution receipt and provider-scan evidence.

Run the local checks only against a disposable PostgreSQL test installation.
The probes create and drop database objects and some install a test fixture:

```sh
# The root must contain versioned trees such as
# /path/to/disposable/postgresql/17/bin/{postgres,pg_config,psql}.
export PG_INSTALL_ROOT=/path/to/disposable/postgresql
export PG_QI_BUILD_ID=$(git rev-parse HEAD)
export PG_QI_POSTGRES_BUILD_ID=$(
  PG_CONFIG="$PG_INSTALL_ROOT/17/bin/pg_config" \
  bash .github/scripts/ci-postgres-build-id.sh 17
)
make PG_CONFIG="$PG_INSTALL_ROOT/17/bin/pg_config" PG_QI_TESTING=0 install
make -C tests/outer_hook \
  PG_CONFIG="$PG_INSTALL_ROOT/17/bin/pg_config" clean all install
export PGHOST=/path/to/private/socket
export PGUSER=$(id -un)
# Start that cluster with shared_preload_libraries='pg_duckdb,pg_qi_outer_test,pg_qi'.
bash tests/phase7/verify_noninterference.sh 17 /tmp/pgqi-noninterference
bash tests/outer_hook/verify_runtime.sh 17 /tmp/pgqi-runtime preloaded
bash scripts/phase4c/run-benchmark.sh 17 50 500 /tmp/pgqi-benchmark
python3 -m unittest tests.phase7.test_pq42_ci
```

Keep both build-identity variables exported: the benchmark deliberately
rebuilds `pg_qi` and refuses to continue if that output differs from the
installed production library. The exact source-output/provider manifest is a
hosted CI artefact; a local run without the retained PostgreSQL and pg_duckdb
source build trees is exploratory evidence, not a substitute for that gate.
