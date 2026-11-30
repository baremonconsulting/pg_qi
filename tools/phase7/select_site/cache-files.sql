WITH base AS (
    SELECT oid, reltoastrelid FROM pg_class WHERE oid = 'comparison_heap'::regclass
), tables(oid) AS (
    SELECT oid FROM base
    UNION ALL
    SELECT reltoastrelid FROM base WHERE reltoastrelid <> 0
), files(oid) AS (
    SELECT oid FROM tables
    UNION ALL
    SELECT indexrelid FROM pg_index WHERE indrelid IN (SELECT oid FROM tables) AND indisvalid
)
SELECT pg_relation_filepath(oid) FROM files ORDER BY oid;
