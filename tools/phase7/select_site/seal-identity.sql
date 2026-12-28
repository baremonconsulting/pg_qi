-- The expected physical identity of the verified heap. The site validates it
-- again in every postmaster before a fitted or collecting window can be used.
SELECT s.system_identifier, k.timeline_id, d.oid, c.oid,
       CASE WHEN c.reltablespace = 0 THEN d.dattablespace ELSE c.reltablespace END,
       pg_relation_filenode(c.oid), pg_relation_size(c.oid),
       current_setting('block_size'), pg_relation_filepath(c.oid)
FROM pg_catalog.pg_class c
CROSS JOIN pg_catalog.pg_database d
CROSS JOIN pg_catalog.pg_control_system() s
CROSS JOIN pg_catalog.pg_control_checkpoint() k
WHERE c.oid = 'public.comparison_heap'::regclass AND d.datname = current_database();
