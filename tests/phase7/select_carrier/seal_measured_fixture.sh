#!/usr/bin/env bash
# Independently verify the controlled functional fixture, then bind its identity.
# Call only on the private freshly loaded and analysed fixture, with no other clients.
set -euo pipefail
config=${PG_CONFIG:?private pg_config required}
socket=${1:?private socket required}
header=${2:?new fixture binding header required}
pgbin=$("$config" --bindir)
proof_file=$(cd "$(dirname "$0")/../../../tools/phase7/select_site" && pwd)/comparison-heap-proof.sql
test ! -e "$header"
identity_query=$(cat <<'SQL'
SELECT s.system_identifier, k.timeline_id, d.oid, c.oid,
       CASE WHEN c.reltablespace = 0 THEN d.dattablespace ELSE c.reltablespace END,
       pg_relation_filenode(c.oid), pg_relation_size(c.oid) / current_setting('block_size')::int,
       c.relfrozenxid::text, c.relminmxid::text
FROM pg_class c CROSS JOIN pg_database d CROSS JOIN pg_control_system() s CROSS JOIN pg_control_checkpoint() k
WHERE c.oid = 'public.comparison_heap'::regclass AND d.datname = current_database()
    AND c.relkind='r' AND c.relpersistence='p'
    AND c.relam=(SELECT oid FROM pg_am WHERE amname='heap');
SQL
)
proof=$("$pgbin/psql" -XAtq -v ON_ERROR_STOP=1 -h "$socket" postgres \
    -c 'BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY' -f "$proof_file" \
    -c "$identity_query" -c COMMIT)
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
