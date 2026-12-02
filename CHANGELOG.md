# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project intends to use semantic versioning once its public interfaces stabilise.

## [Unreleased]

### Added

- Execution-time `qualified` routing for general SELECTs. A registered
  provider proposes each candidate for the actual snapshot, typed inputs,
  protocol and invocation. pg_qi delegates only when the provider's versioned
  capability proofs, transport records and resource grant pass, and a site
  calibration bound to the exact binaries shows a benefit. Otherwise the
  native plan runs. `pg_qi.qualified_evidence` and DEBUG1 traces record each
  decision. A portal that is read again goes only to a provider that can
  resume it in every later context, and a cursor that `WHERE CURRENT OF` can
  reach stays native. The planner-time `allowlist`, `bound` and `shadow`
  modes remain as lab modes.

- A source build and a Qualified beta check for the pinned PostgreSQL 18.7,
  patched pg_duckdb and DuckDB stack. The beta check verifies installation,
  routing receipts and qualified read behaviour. Its measured run fits and
  confirms a calibration for the exact installed binaries.
  [Beta operator guide](docs/public-beta.md)

- A [documentation index](docs/README.md) for installation, operation,
  architecture and test evidence, linked from the project README.
- Experimental routing for qualified generated analytical reads during
  extended-protocol Bind. It checks eligibility, reviewed result equivalence
  and measured savings for the current typed values, including NULL. Generic
  plans and missing or expired evidence pass through.
- Exact-site `COUNT(*)` semantic qualification for decision-only shadow,
  with typed differential evidence and an independently approved, expiring
  certificate. The routing and recommendation activation boundaries are unchanged.
- Fail-closed plan-lifecycle correlation for simple and prepared execution,
  including cached-plan abstention, DDL replan evidence and SQL/libpq tests.
  SQL `EXECUTE` is now identified as a proven lifecycle context, while its
  allow-list policy remains decision-only and cannot request delegation.
- A decision-only conservative benefit model with checked integer bounds,
  profile format v2 and private benefit evidence.
- A private, bounded, backend-local V2 decision snapshot with atomic
  publication, role-safe `SHOW` read-back, strict readers, and lifecycle tests.
- Private `SHOW pg_qi.stats_confidence` evidence with fail-closed freshness
  reasons and PostgreSQL 16–19 lifecycle coverage.
- Bounded, build-bound model/resource profiles with SIGHUP-time parsing,
  per-decision expiry, atomic backend-local replacement and private evidence.
- A stricter direct-client proof that prevents deferred trigger and referential
  integrity planning during transaction completion from entering V1 or V2.
- Reservation of the `pg_qi` GUC prefix so misspelled or unknown parameters
  fail instead of becoming placeholder settings.
- An inert `shadow_p0` routing mode with exhaustive fail-closed dispatch,
  bounded pre-planning facts and production non-interference regression tests.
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
- An experimental `pg_qi.routing_mode = allowlist` policy, disabled by
  default and restricted to superusers.
- Production context tracking for executor, utility, nested and outer-hook
  isolation, with authoritative positive DuckDB verification.
- A CI-only planner-hook fixture that verifies nested force masking and later
  outer-hook rejection on every supported PostgreSQL major.

### Changed

- Update the target provider to pg_duckdb 1.2.2 with embedded DuckDB 2.0.1.
  Build-bound certificates and model profiles require fresh evidence for
  the new provider.
- Bound routing confirms eligibility from the provider's whole-query plan.
  It supports bounded built-in Bind values and returns to native planning
  with the original parameters on a clean decline. Existing rules need a
  fresh qualification key.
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
- The production planner hook can make a scoped delegation request only when
  explicit local policy and every fail-closed gate allow it. Default behaviour
  remains observational pass-through.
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
- Production builds now load into PostgreSQL servers built with
  `--enable-cassert`. `pg_qi.bound_policy` was hidden from `SHOW ALL` without
  also being excluded from the sample configuration, which fails PostgreSQL
  16 and later's setting check at startup.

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
  [duckdb/pg_duckdb#1150](https://github.com/duckdb/pg_duckdb/issues/1150)
- Routing defaults to `off`. The beta qualification covers `qualified`
  mode on the pinned stack. The planner-time modes remain lab paths.
  [Configuration and evidence](docs/configuration.md)
- The planner-time modes need `pg_duckdb` to provide a real, resettable
  `duckdb.force_execution` GUC before `pg_qi` is initialised. The production
  build loads without it.
