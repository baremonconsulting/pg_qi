# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project intends to use semantic versioning once its public interfaces stabilise.

## [Unreleased]

- Licence the first-party core prospectively under AGPL-3.0-only, with
  original provider/interface and benchmark terms, historical Apache-2.0
  grants and notices preserved. Document the path boundaries and source
  distribution requirements; no functional routing change.

- Support the exact PostgreSQL 18.7 pg_stat_statements hook chain for the
  monitored pilot, with query ID and call accounting through the original
  PostgreSQL executor hooks, calibration version 11 and separately measured
  monitoring profiles. Unrecognised chains keep the native plan.

- Record exact source archives and per-gate evidence for beta qualification.
- Require every planned lane in the measured site's confirmation report.
- Restore complete ASan explain-guard coverage with the pg_duckdb 1.2.3
  pin, retiring the historical scoped provider exclusion.
- Suppress repeated slow successful materialized delegations in the exact
  calibrated backend-local context, with bounded cooldown and recovery
  attempts, pre-scan native refusal and independent fitted-site evidence.
  [Completion feedback](docs/production-decision-contract.md#completion-feedback)
- Preserve completion-feedback history across reversible calibration expiry
  and refuse after invalid monotonic evidence. Verify checked clock reads,
  cooldown boundaries, budget regressions and reset with injected clocks.
- Use PostgreSQL 19's renamed system-clock selector for checked routing
  intervals and exercise its independence from optional TSC instrumentation.
- Verify current QIB-06 routing receipts, including calibrated private
  completion retries and declared spill, with fresh execution sequences.
  Preserve historical report evaluation. Apply the exact 90-percent recovery
  headroom and correct PGXS budget dependencies.
  [Integrated qualification](docs/qualification-results/d599f796.md)
- Let the measured-site lab and the QIB-06 pilot use a separately fitted
  `work_mem` of 64 MB, and bind the observed PostgreSQL memory and I/O settings
  to the calibration and the evidence. The default profile stays at 4 MB.
- Record the storage of the QIB-06 fixture in the run manifest, with a check
  for steady single reads and a helper for a memory-backed device with a
  constant response time. Gates, limits and workload are unchanged.
  [Storage of the fixture](tools/phase7/qib06/README.md#storage-of-the-fixture)
- Report two passing QIB-06 confirmations of the 64 MB profile on a memory-backed
  device with a constant response time. The FAIL results of the profile on a
  Standard HDD stand.
  [Record and recommendations](docs/qualification-results/40e29c7a.md)

## [0.1.0-beta.1] - 2026-12-03

The first public technical beta targets isolated PostgreSQL 18.7 evaluation
with patched pg_duckdb 1.2.2 and DuckDB 2.0.1 on Linux x86_64.
[Release](https://github.com/baremonconsulting/pg_qi/releases/tag/v0.1.0-beta.1) · [Qualification evidence](docs/public-beta-evidence.md)

### Added

- Execution-time `qualified` routing for general SELECTs. A registered
  provider proposes each candidate for the actual snapshot, typed inputs,
  protocol and invocation. pg_qi delegates only when the provider's versioned
  capability proofs, transport records and resource grant pass, and a site
  calibration bound to the exact binaries shows a benefit. Otherwise the
  native plan runs. `pg_qi.qualified_evidence` and DEBUG1 traces record each
  decision. A portal that is read again goes only to a provider that can
  resume it in every later context, and a cursor that `WHERE CURRENT OF` can
  reach stays native.

- A source build and a Qualified beta check for the pinned PostgreSQL 18.7,
  patched pg_duckdb and DuckDB stack. The beta check verifies installation,
  routing receipts and qualified read behaviour. Its measured run fits and
  confirms a calibration for the exact installed binaries.
  [Beta operator guide](docs/public-beta.md)

- A [documentation index](docs/README.md) for installation, operation,
  architecture and test evidence, linked from the project README.
- Exact-site `COUNT(*)` semantic qualification for decision-only shadow,
  with typed differential evidence and an independently approved, expiring
  certificate for the P0 record.
- Fail-closed plan-lifecycle correlation for simple and prepared execution,
  including cached-plan abstention, DDL replan evidence and SQL/libpq
  tests. SQL `EXECUTE` can publish an attributable shadow event.
- A decision-only conservative benefit model with checked integer bounds,
  profile format v2 and private benefit evidence.
- A private, backend-local V3 decision snapshot with atomic P0 and SELECT
  subrecords, role-safe `SHOW` read-back and strict historical readers.
- Private `SHOW pg_qi.stats_confidence` evidence with fail-closed freshness
  reasons and PostgreSQL 16–19 lifecycle coverage.
- Bounded, build-bound model/resource profiles with SIGHUP-time parsing,
  per-decision expiry, atomic backend-local replacement and private evidence.
- A stricter direct-client proof that prevents deferred trigger and referential
  integrity planning during transaction completion from entering V1 or V2.
- Reservation of the `pg_qi` GUC prefix so misspelled or unknown parameters
  fail instead of becoming placeholder settings.
- PGQI-4C production-only pilot evidence harness, same-session diagnostics,
  isolated rollback drill and operator cookbook.
- Production request benchmark for the manual workflow; WP11 remains
  historical Spike evidence.
- Outer-hook fixture coverage for restoration after an error raised after an
  owned force request, without production failpoints.

- Initial PGXS extension skeleton.
- Transparent planner-hook chaining.
- `pg_qi.enabled` configuration parameter.
- `qi.version()` and `qi.is_preloaded()` diagnostics.
- Regression-test and CI foundations for PostgreSQL 16–18.
- PostgreSQL 16–18 planner compatibility layer.
- Backend-local delegation frames, provenance tracking and error-safe scoped
  restoration of `duckdb.force_execution`.
- Authoritative plan-tree detection for `DuckDBScan`.
- A backend-local one-shot delegation mechanism for the Spike 1 test harness.
- S0–S11 integration coverage for errors, nested planner re-entry, prepared
  statements, plan invalidation, utility paths and parallel-worker isolation.
- Concurrency smoke testing and a layer-separated benchmark harness.
- A separate `pg_qi_spike_test` extension for test-only SQL interfaces.
- PostgreSQL 19 RC2 source-build coverage in the compile, regression and
  integration matrices.
- A fail-closed Query-tree classifier prototype and a frozen differential
  semantics corpus for the WP14.2 technical gate.
- Current architecture and safety-boundary documentation, plus the normative
  production decision contract for the next routing stage.
- A production-built, backend-local PGQI-4A shadow decision record exposed by
  read-only `pg_qi.shadow_*` settings.
- A conservative shadow eligibility classifier covering security context,
  sampling, inheritance, parameters, grouping, ordering, aggregates, casts
  and functions with deny-by-default outcomes.
- Shadow regression jobs for the production build on PostgreSQL 16–19 RC2.
- Production context tracking for executor, utility, nested and outer-hook
  isolation, with authoritative positive DuckDB verification.
- A CI-only planner-hook fixture that verifies nested force masking and later
  outer-hook rejection on every supported PostgreSQL major.

### Changed

- Update the target provider to pg_duckdb 1.2.2 with embedded DuckDB 2.0.1.
  Build-bound certificates and model profiles require fresh evidence for
  the new provider.
- The public modes are `off`, `shadow` and `qualified`. `shadow` gathers
  P0 and SELECT evidence using one downstream planner call. Upgrade
  preflight identifies retired assignments, and new measurements retain
  the exact routing modes in versioned plans and evidence.
  [Upgrade and rollback](docs/public-beta-rollback.md)
- Hardened the CI PGDG repository bootstrap against transient TLS failures
  with bounded retries, exact signing-key fingerprint validation and atomic
  keyring installation.
- Validated the temporary GUC-based `pg_duckdb` adapter on PostgreSQL 16, 17
  and 18 with pinned dependency versions; Spike 1 concluded with verdict A.
- Made the default build production-only. Spike GUCs, failpoints, synthetic
  re-entry, benchmark modes, test SQL functions and backend-exit evidence are
  compiled only when `PG_QI_TESTING=1`.
- CI now compiles both production and test variants, rejects test-surface
  leakage from the production library and runs regression plus S0–S11 matrices
  across all supported PostgreSQL versions.
- Provider selection takes place during qualified execution. Production
  preserves caller-owned provider force and keeps routing off by default.
- Record estimated DuckDB spill risk for supported fixed-width grouping,
  DISTINCT and sort plans in decision-only shadow mode. Record why the benefit
  model abstains when a memory estimate or spill resources are uncertain.
  Expose each shape's warning threshold as a PostgreSQL setting.

### Fixed

- Preserve the client statement's `pg_qi.shadow_*` evidence when the DuckDB
  heap reader or nested SQL plans another query during execution.
- A DuckDB-executed query no longer crashes the backend when `auto_explain`
  logs its plan. pg_duckdb's EXPLAIN callback re-executed the query outside an
  `EXPLAIN` command, without an active snapshot for simple-protocol queries.
  Preloaded `pg_qi` now hides that callback for DuckDB scans not prepared for
  `EXPLAIN`; such plans still show the `DuckDBScan` node.
- Production builds load into PostgreSQL servers built with
  `--enable-cassert`. Hidden settings are excluded from the sample inventory.

### Removed

- The planner-time `allowlist`, `bound` and `shadow_p0` mode names and the
  bound-only settings. Previously sealed evidence remains readable with its
  recorded schema and original routing vocabulary.

### Security

- Removed invasive Spike 1 controls and diagnostics from the default shared
  library and production SQL extension surface.

### Known limitations

- A plan-only `EXPLAIN` of a DuckDB plan can make pg_duckdb fall back to
  PostgreSQL for later queries in the same transaction. Inspect the plan in a
  separate transaction before running the query.
- When `auto_explain` logs it, `EXPLAIN ANALYZE` of a DuckDB-executed query
  that scans a PostgreSQL table makes pg_duckdb 1.2.2 read freed memory. The
  log can show corrupted text for pg_duckdb's internal scan query. Ordinary
  queries and `EXPLAIN` without `ANALYZE` are not affected. The provider
  branch that `qualified` mode uses keeps the text alive, also for the scans
  of a delegated read that `auto_explain` logs.
  Upstream fixed this on its main branch after the stock 1.2.2 tag.
  [Issue #1150](https://github.com/duckdb/pg_duckdb/issues/1150) · [Upstream fix #1153](https://github.com/duckdb/pg_duckdb/pull/1153)
- Routing defaults to `off`. The beta qualification covers `qualified`
  mode on the pinned stack. The planner-time modes remain lab paths.
  [Configuration and evidence](docs/configuration.md)
- The planner-time modes need `pg_duckdb` to provide a real, resettable
  `duckdb.force_execution` GUC before `pg_qi` is initialised. The production
  build loads without it.
