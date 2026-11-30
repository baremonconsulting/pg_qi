#!/usr/bin/env bash
set -euo pipefail

output=${1:?private test directory is required}
config=${PG_CONFIG:-pg_config}
pgbin=$("$config" --bindir)
module=$(cd "$(dirname "$0")" && pwd)
test ! -e "$output"
mkdir -m 0700 "$output"
output=$(realpath "$output")
mkdir -m 0700 "$output/socket"

make -C "$module" PG_CONFIG="$config" clean all >"$output/build.log" 2>&1
cp "$module/pg_qi_select_carrier_lab.so" "$output/"
"$pgbin/initdb" --no-sync --no-locale --auth=trust -D "$output/data" >"$output/initdb.log"
"$pgbin/pg_ctl" -D "$output/data" -l "$output/postmaster.log" -w start \
    -o "-k $output/socket -c listen_addresses= -c shared_preload_libraries=$output/pg_qi_select_carrier_lab"
cleanup() {
    "$pgbin/pg_ctl" -D "$output/data" -m fast -w stop >>"$output/cleanup.log"
}
trap cleanup EXIT

"$pgbin/psql" -XqAt -h "$output/socket" -v ON_ERROR_STOP=1 postgres >"$output/results.txt" 2>"$output/errors.txt" <<'SQL'
CREATE TABLE candidate(id bigint PRIMARY KEY, label varchar(18));
INSERT INTO candidate VALUES (1, 'alpha'), (2, 'beta');
CREATE ROLE partial_reader;
GRANT SELECT(id) ON candidate TO partial_reader;
SET max_parallel_workers_per_gather = 0;
SET pg_qi_carrier_lab.enabled = on;

SELECT label FROM candidate WHERE id = 1;
SHOW pg_qi_carrier_lab.last_start;
SET plan_cache_mode = force_custom_plan;
SELECT label FROM candidate WHERE id = $1
\bind 2
\g
SHOW pg_qi_carrier_lab.last_start;

SET plan_cache_mode = force_generic_plan;
PREPARE candidate_generic(bigint) AS SELECT label FROM candidate WHERE id = $1;
EXECUTE candidate_generic(1);
SHOW pg_qi_carrier_lab.last_start;
SET pg_qi_carrier_lab.enabled = off;
EXECUTE candidate_generic(2);
SHOW pg_qi_carrier_lab.last_start;

SET ROLE partial_reader;
\set ON_ERROR_STOP off
SELECT label FROM candidate WHERE false;
\echo NATIVE :SQLSTATE
RESET ROLE;
SET pg_qi_carrier_lab.enabled = on;
SET ROLE partial_reader;
SELECT label FROM candidate WHERE false;
\echo CARRIER :SQLSTATE
RESET ROLE;
SQL

python3 - "$output/results.txt" <<'PY'
import sys
from pathlib import Path

lines = Path(sys.argv[1]).read_text().splitlines()
expected = [
    "alpha", "starts=1;origin=simple;param_uses=0;typed=on;acl=1;snapshot=on",
    "beta", "starts=2;origin=cached;param_uses=1;typed=on;acl=1;snapshot=on",
    "alpha", "starts=3;origin=cached;param_uses=1;typed=on;acl=1;snapshot=on",
    "beta", "starts=4;origin=cached;param_uses=1;typed=on;acl=1;snapshot=on",
    "NATIVE 42501", "CARRIER 42501",
]
assert lines == expected, (lines, expected)
print("Copied AST, typed Bind, generic reuse, active snapshot and original ACL verified")
PY
