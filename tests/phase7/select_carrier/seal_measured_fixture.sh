#!/usr/bin/env bash
# Independently verify the controlled functional fixture, then bind its identity.
# Call only on the private freshly loaded and analysed fixture, with no other clients.
set -euo pipefail
config=${PG_CONFIG:?private pg_config required}
socket=${1:?private socket required}
header=${2:?new fixture binding header required}
pgbin=$("$config" --bindir)
test ! -e "$header"
proof=$("$pgbin/psql" -XAtq -v ON_ERROR_STOP=1 -h "$socket" postgres <<'SQL'
BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY;
SELECT count(*) = 2100000 AND count(DISTINCT id) = 2100000
    AND min(id) = 1 AND max(id) = 2100000
    AND coalesce(bool_and(
        aa IS NOT DISTINCT FROM (((hashint8(id * 8 + 1)::bigint + 2147483648) % 62500 - 31250)::smallint)
        AND ab IS NOT DISTINCT FROM (((hashint8(id * 8 + 2)::bigint + 2147483648) % 58640 - 29320)::smallint)
        AND ac IS NOT DISTINCT FROM (((hashint8(id * 8 + 3)::bigint + 2147483648) % 31850 - 15925)::smallint)
        AND ad IS NOT DISTINCT FROM (((hashint8(id * 8 + 4)::bigint + 2147483648) % 51390 - 25695)::smallint)
        AND ae IS NOT DISTINCT FROM (((hashint8(id * 8 + 5)::bigint + 2147483648) % 59120 - 29560)::smallint)
        AND af IS NOT DISTINCT FROM (((hashint8(id * 8 + 6)::bigint + 2147483648) % 51230 - 25615)::smallint)
        AND ag IS NOT DISTINCT FROM (((hashint8(id * 8 + 7)::bigint + 2147483648) % 63870 - 31935)::smallint)
    ), false)
    AND (SELECT count(*) FROM pg_statistic WHERE starelid='public.comparison_heap'::regclass
         AND NOT stainherit AND staattnum BETWEEN 1 AND 8) = 8
    AND (SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend') = 1
    AND NOT EXISTS (SELECT FROM pg_prepared_xacts)
    AND NOT pg_is_in_recovery()
    AND current_setting('autovacuum') = 'off'
    AND current_setting('wal_level') IN ('replica', 'logical')
FROM public.comparison_heap;
SELECT s.system_identifier, k.timeline_id, d.oid, c.oid,
       CASE WHEN c.reltablespace = 0 THEN d.dattablespace ELSE c.reltablespace END,
       pg_relation_filenode(c.oid), pg_relation_size(c.oid) / current_setting('block_size')::int,
       c.relfrozenxid::text, c.relminmxid::text
FROM pg_class c CROSS JOIN pg_database d CROSS JOIN pg_control_system() s CROSS JOIN pg_control_checkpoint() k
WHERE c.oid = 'public.comparison_heap'::regclass AND d.datname = current_database()
    AND c.relkind='r' AND c.relpersistence='p'
    AND c.relam=(SELECT oid FROM pg_am WHERE amname='heap');
COMMIT;
SQL
)
mapfile -t lines <<<"$proof"
[[ ${#lines[@]} == 2 && ${lines[0]} == t ]]
IFS='|' read -r system timeline database relation tablespace filenumber blocks frozen_xid min_mxid <<<"${lines[1]}"
for value in "$system" "$timeline" "$database" "$relation" "$tablespace" "$filenumber" "$blocks" "$frozen_xid" "$min_mxid"; do
    [[ $value =~ ^[0-9]+$ ]]
done
[[ $blocks != 0 ]]
{
    printf '/* Generated from the independently verified functional fixture. */\n'
    printf '#define SITE_FIXTURE_SYSTEM_ID UINT64CONST(%s)\n' "$system"
    printf '#define SITE_FIXTURE_TIMELINE %sU\n' "$timeline"
    printf '#define SITE_FIXTURE_DATABASE %sU\n' "$database"
    printf '#define SITE_FIXTURE_RELATION %sU\n' "$relation"
    printf '#define SITE_FIXTURE_TABLESPACE %sU\n' "$tablespace"
    printf '#define SITE_FIXTURE_FILENUMBER %sU\n' "$filenumber"
    printf '#define SITE_FIXTURE_BLOCKS %sU\n' "$blocks"
    printf '#define SITE_FIXTURE_FROZEN_XID %sU\n' "$frozen_xid"
    printf '#define SITE_FIXTURE_MIN_MXID %sU\n' "$min_mxid"
} >"$header"
printf 'Verified functional fixture relation %s, %s blocks, database %s\n' "$relation" "$blocks" "$database"
