#!/usr/bin/env bash
set -euo pipefail

output=${1:?stock provider evidence file is required}
config=${PG_CONFIG:?pg_config of the stock provider test installation is required}
pgbin=$("$config" --bindir)

"$pgbin/psql" -XqAt -v ON_ERROR_STOP=1 postgres >"$output" <<'SQL'
CREATE EXTENSION IF NOT EXISTS pg_duckdb;
CREATE EXTENSION IF NOT EXISTS pg_qi;
CREATE TABLE pgqi_stock_read(k integer);
INSERT INTO pgqi_stock_read VALUES (10), (20), (NULL);
ANALYZE pgqi_stock_read;
BEGIN READ ONLY;
SET LOCAL duckdb.force_execution = off;
SET LOCAL pg_qi.routing_mode = off;
SELECT count(k), sum(k) FROM pgqi_stock_read;
SET LOCAL pg_qi.routing_mode = qualified;
SELECT count(k), sum(k) FROM pgqi_stock_read;
SHOW pg_qi.qualified_evidence;
COMMIT;
DROP TABLE pgqi_stock_read;
SQL

diff -u - "$output" <<'EXPECTED'
2|30
2|30
not_observed;reason=provider;engine=postgresql
EXPECTED
