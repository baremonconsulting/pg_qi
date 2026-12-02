# Stop qualified routing and restore the beta stack

Use this procedure on the isolated beta instance. Record the PostgreSQL
version, SQL extension version, pg_qi revision, provider tree and engine
from the installation manifest. Keep the matching versioned PostgreSQL
prefix, site module, fitted calibration, configuration files and
checksums available for recovery.

## Stop new delegations

1. Pause work entering the affected connection pool. In each affected
   session, set `pg_qi.routing_mode = off` and verify the effective setting
   with `SHOW pg_qi.routing_mode`. Keep `duckdb.force_execution = off` for
   the PostgreSQL path. Set the same defaults in the connection setup for
   new sessions and verify them before resuming the pool. Check session,
   role and database overrides when a connection reports a different value.
2. Complete or explicitly close any accepted open portal before reusing
   its connection. Use SQL `CLOSE` for a declared cursor or the client's
   portal-close operation for an extended-protocol portal. Ending the
   transaction also closes ordinary portals. Close holdable cursors
   explicitly when returning their connection to the pool.
3. Execute a known simple read and re-execute a prepared statement in a
   stopped session. Verify matching values and the actual PostgreSQL plan
   using `EXPLAIN (ANALYZE, COSTS OFF)` on a read that is safe to repeat.
   The executed plan is the per-read witness while routing is off.

## Restore the complete stack

1. Capture the effective preload order and the routing, memory and
   provider settings of the running configuration. Save identities for
   `postgres`, `pg_qi.so`, `pg_duckdb.so`, `libduckdb.so` and the site
   module. Retain the calibration's build identities, validity window and
   fitted windows with the settings that produced them.
2. Drain the beta sessions and stop PostgreSQL. Select the saved matching
   installation prefix and site module. Use that prefix's `pg_config` to
   resolve its `--bindir` and `--pkglibdir`. Verify the saved checksums and
   SQL extension version before resuming application traffic.
3. Restore the saved preload list and configuration, and start with the
   restored prefix's `pg_ctl`. Verify the server version, installed
   extension version, effective settings and the restored binary and
   calibration digests. Leave routing off for the first native control.
4. On the isolated control connection, use the saved valid calibration
   and enable `qualified`. Run the saved control query against the same
   data and read `pg_qi.qualified_evidence` in that session. Confirm matching
   results, `engine=duckdb`, `reason=selected` and a positive
   `provider_scans`. If the calibration's validity window has elapsed, fit
   a new calibration for the restored stack before this check.
   [Measured site procedure](../tools/phase7/select_site/README.md)
