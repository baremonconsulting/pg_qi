-- Fingerprint the exact planner inputs for this ordinary, narrow heap. Binary
-- records retain type identities, NULLs and the sampled statistics arrays.
SELECT encode(sha256(
           record_send(ROW(c.oid, c.relnamespace, c.relname, c.reltype,
                           c.relam, c.relfilenode, c.reltablespace,
                           c.relpages, c.reltuples, c.relallvisible,
                           c.relfrozenxid, c.relminmxid, c.reloptions))
           || attrs.bytes || stats.bytes), 'hex')
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
CROSS JOIN LATERAL (
    SELECT count(*) AS columns,
           string_agg(record_send(ROW(a.attnum, a.attname, a.atttypid,
                                      a.atttypmod, a.attlen, a.attbyval,
                                      a.attalign, a.attstorage, a.attcompression,
                                      a.attnotnull, a.atthasdef, a.attidentity,
                                      a.attgenerated, a.attcollation,
                                      a.attstattarget, a.attoptions)),
                      ''::bytea ORDER BY a.attnum) AS bytes,
           bool_and(NOT a.attisdropped AND NOT a.atthasmissing
                    AND a.attinhcount = 0 AND a.attislocal) AS ordinary
    FROM pg_catalog.pg_attribute a
    WHERE a.attrelid = c.oid AND a.attnum > 0
) attrs
CROSS JOIN LATERAL (
    SELECT count(*) AS columns,
           string_agg(record_send(s), ''::bytea ORDER BY s.staattnum, s.stainherit) AS bytes,
           bool_and(NOT s.stainherit AND s.staattnum BETWEEN 1 AND 8) AS ordinary
    FROM pg_catalog.pg_statistic s
    WHERE s.starelid = c.oid
) stats
WHERE n.nspname = 'public' AND c.relname = 'comparison_heap'
  AND c.relkind = 'r' AND c.relpersistence = 'p'
  AND c.relam = (SELECT oid FROM pg_catalog.pg_am WHERE amname = 'heap')
  AND c.relnatts = 8 AND attrs.columns = 8 AND attrs.ordinary
  AND stats.columns = 8 AND stats.ordinary
  AND c.relpages > 0 AND c.reltuples > 0 AND c.relallvisible = c.relpages
  AND NOT c.relhasindex AND c.reltoastrelid = 0 AND c.relchecks = 0
  AND NOT c.relhasrules AND NOT c.relhastriggers AND NOT c.relhassubclass
  AND NOT c.relispartition AND NOT c.relrowsecurity AND NOT c.relforcerowsecurity
  AND NOT EXISTS (SELECT FROM pg_catalog.pg_index WHERE indrelid = c.oid)
  AND NOT EXISTS (SELECT FROM pg_catalog.pg_inherits WHERE inhrelid = c.oid)
  AND NOT EXISTS (SELECT FROM pg_catalog.pg_statistic_ext WHERE stxrelid = c.oid);
