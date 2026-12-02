# Stop qualified routing and restore the beta stack

Use this procedure on the isolated beta instance. Record the PostgreSQL
version, SQL extension version, pg_qi revision, provider tree and engine
from the installation manifest. Keep the matching versioned PostgreSQL
prefix, site module, fitted calibration, configuration files and
checksums available for recovery.

## Upgrade routing configuration

Before changing the loaded binaries, run the preflight against the existing
cluster with an administrator connection. It reads `pg_file_settings`,
including `postgresql.auto.conf` from `ALTER SYSTEM`, and the database and
role overrides in `pg_db_role_setting`. It also checks the effective mode in
its own session. Supply the connection options and credentials using the
normal `psql` configuration.

```bash
PG_CONFIG=/path/to/old/bin/pg_config \
  bash scripts/beta/check-routing-config.sh --dbname=postgres
```

Inventory startup SQL from every pool and application, per-service `PGOPTIONS`
and `pg_service.conf`, and effective routing on existing physical sessions.
Check sources with the same startup environment that each service uses.
Only `off`, `shadow` and `qualified` are valid. Replace any active legacy
`shadow_p0`, `allowlist` or `bound` assignment explicitly. Use `off` for the
first boot. Review `shadow` separately for passive observation and requalify
the exact stack before choosing `qualified`. Remove retired `pg_qi.bound_*`
settings from active configuration. Retain the prior configuration and signed
measurements with their original meanings for rollback and evidence review.

Pause and drain the pool, close every portal and reconnect after restarting
the server with the new prefix. The restart retires prepared statements and
plans compiled under the old policy. Verify `SHOW pg_qi.routing_mode` on the
new physical sessions before resuming the pool. Re-run the preflight if an
assignment was corrected. A stale effective file value prevents startup
with SQLSTATE `22023`. Resolve the reported assignment and restart again.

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
2. Drain the beta sessions and stop PostgreSQL. Retire the pooled physical
   connections and their prepared plans. Select the saved matching
   installation prefix and site module. Use that prefix's `pg_config` to
   resolve its `--bindir` and `--pkglibdir`. Verify the saved checksums and
   SQL extension version before resuming application traffic.
3. Restore the saved preload list and configuration for that release, and start with the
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
