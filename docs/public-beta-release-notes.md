# Public technical beta release notes

The proposed source release is `v0.1.0-beta.1`. Its target is isolated
evaluation on Linux x86_64 with PostgreSQL 18.7, the pinned patched
pg_duckdb 1.2.2 provider and DuckDB 2.0.1. The source commit and checksums
in the release evidence identify the build. PostgreSQL reports SQL
extension version `0.0.1`.
[Build and operate the beta](public-beta.md) · [Source and notices](public-beta-distribution.md)

## What to evaluate

- Routing starts `off`. Superusers can select `qualified` for explicitly
  calibrated sessions. The router keeps the native plan until the provider
  and site prove eligibility, safety and benefit for that execution.
- The qualified receipt records the engine, reason and provider scan count.
  PostgreSQL keeps the read when capability, snapshot, capacity or
  calibrated benefit is unproved. Use receipt version 1 for automated
  interpretation alongside the documented fields and reasons.
- The measured reference site covers one fully cached, read-only workload
  with a literal and a custom typed Bind, materialised results and text
  output. Use the paired timings and uncertainty bound from the report
  attached to the candidate SHA when describing its performance.
- The functional suites cover additional types, protocol paths and
  transaction and portal cases. Calibrate for the delivery mode, fetch
  demand, cache state and concurrency you intend to evaluate.
- The stock pg_duckdb release can load alongside pg_qi and run PostgreSQL
  queries. Qualified delegation requires the versioned ABI supplied by the
  pinned patch series and a matching site calibration.

[Decision contract](production-decision-contract.md#qualification-of-general-select-routing) · [Benchmark method](../tools/phase7/select_site/README.md)

## Operate and report

Verify actual delegation and a native refusal before evaluation. Keep the
exact build, dependencies and calibration available for STOP and restore.
Report repeatable problems with the stack identity and sanitised receipts.
[STOP and restore](public-beta-rollback.md) · [Support](public-beta-support.md) · [Known issues](../README.md#known-issues)

## Proposed GitHub About text

> PostgreSQL extension for evidence-based SELECT routing between PostgreSQL and pg_duckdb, with auditable decisions and default-off operation.
