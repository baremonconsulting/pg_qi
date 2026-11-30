#!/usr/bin/env bash
set -euo pipefail

output=${1:?private test directory is required}
config=${PG_CONFIG:?pg_config of the private installed provider is required}
provider=${PG_DUCKDB_SOURCE:?patched provider source directory is required}
pgbin=$("$config" --bindir)
pglib=$("$config" --pkglibdir)
module=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=witness.sh
source "$module/witness.sh"
cmp "$provider/include/pgduckdb/pgduckdb_local_types.h" "$module/../../../src/include/pg_qi/pgduckdb_local_types.h"
cmp <(sed 's@pgduckdb/pgduckdb_local_types.h@pg_qi/pgduckdb_local_types.h@' "$provider/include/pgduckdb/pgduckdb_local_read.h") "$module/../../../src/include/pg_qi/pgduckdb_local_read.h"
test ! -e "$output"
mkdir -m 0700 "$output"
output=$(realpath "$output")
trap 'finish_select_suite "$?" "$pgbin" "$output"' EXIT
mkdir -m 0700 "$output/socket"

make -C "$module" PG_CONFIG="$config" PG_DUCKDB_SOURCE="$provider" clean all >"$output/build.log" 2>&1
cp "$module/pg_qi_select_carrier_lab.so" "$output/"
record_select_source pg_qi "$module/../../.." "$output/pg_qi-source.sha256" src tests/phase7/select_carrier deps sql \
    Makefile pg_qi.control pg_qi_spike_test.control
record_select_source pg_duckdb "$provider" "$output/pg_duckdb-source.sha256" src include sql Makefile Makefile.global \
    pg_duckdb.control
sha256sum "$pgbin/postgres" "$pglib/"{pg_duckdb.so,libduckdb.so} "$output/pg_qi_select_carrier_lab.so" \
    | tee "$output/binaries.sha256"
"$pgbin/initdb" --no-sync --no-locale --encoding=UTF8 --auth=trust -D "$output/data" >"$output/initdb.log"
"$pgbin/pg_ctl" -D "$output/data" -l "$output/postmaster.log" -w start \
    -o "-k $output/socket -c listen_addresses= -c shared_preload_libraries=pg_duckdb,$output/pg_qi_select_carrier_lab -c duckdb.enable_external_access=off -c duckdb.autoinstall_known_extensions=off -c duckdb.autoload_known_extensions=off -c duckdb.threads=1 -c duckdb.async_threads=0 -c duckdb.max_workers_per_postgres_scan=0"

"$pgbin/psql" -XqAt -h "$output/socket" -v ON_ERROR_STOP=1 postgres >"$output/results.txt" 2>"$output/errors.txt" <<'SQL'
CREATE EXTENSION pg_duckdb;
CREATE TABLE preview_fact(id bigint PRIMARY KEY, label varchar(18) STORAGE PLAIN);
INSERT INTO preview_fact VALUES (1, 'alpha'), (2, 'beta'), (3, 'gamma');
SET max_parallel_workers_per_gather = 0;
SET pg_qi_carrier_lab.enabled = on;
SET pg_qi_carrier_lab.preview = on;
SELECT count(*) FROM preview_fact WHERE id >= 2;
SHOW pg_qi_carrier_lab.last_preview;

SET duckdb.force_execution = on;
SELECT count(*) FROM preview_fact;
SET duckdb.force_execution = off;

BEGIN READ ONLY;
SELECT count(*) FROM preview_fact WHERE id >= 2;
SHOW pg_qi_carrier_lab.last_preview;
SAVEPOINT after_preview;
SELECT count(*) FROM preview_fact WHERE id >= 2;
SHOW pg_qi_carrier_lab.last_preview;
ROLLBACK TO after_preview;
RELEASE SAVEPOINT after_preview;

SET plan_cache_mode = force_custom_plan;
SELECT count(*) FROM preview_fact WHERE id >= $1
\bind 2
\g
SHOW pg_qi_carrier_lab.last_preview;

SELECT label FROM preview_fact WHERE id = 2;
SHOW pg_qi_carrier_lab.last_preview;

SET pg_qi_carrier_lab.inspect = on;
SELECT count(*) FROM preview_fact WHERE id >= 2;
SHOW pg_qi_carrier_lab.last_preview;
SELECT count(*) FROM preview_fact WHERE id >= $1
\bind 2
\g
SHOW pg_qi_carrier_lab.last_preview;
SAVEPOINT after_inspect;
RELEASE SAVEPOINT after_inspect;
COMMIT;
SQL

python3 - "$output/results.txt" <<'PY'
import sys
from pathlib import Path

actual = Path(sys.argv[1]).read_text().splitlines()
cold = "status=0;slots=1;cols=0;type=0;typmod=-1;no_shared_xact=off;nested=0"
count = "status=3;slots=1;cols=1;type=20;typmod=-1;no_shared_xact=on;nested=0"
varchar = "status=3;slots=1;cols=1;type=25;typmod=-1;no_shared_xact=on;nested=0"
base = ["2", cold, "3", "2", count, "2", cold, "2", count, "beta", varchar, "2", count, "2", count]
assert [line.split(";physical_plan=")[0] for line in actual] == base, actual
for receipt in (actual[-3], actual[-1]):
    assert ";physical_plan=on;" in receipt, receipt
    assert receipt.endswith(";stopped=on;pg_scans=1;pushed=off"), receipt
print("Physical candidates observed before execution, without a PostgreSQL scan or shared DuckDB transaction")
PY

"$pgbin/psql" -XqAt -h "$output/socket" -v ON_ERROR_STOP=1 postgres >"$output/adoption.txt" 2>"$output/adoption-errors.txt" <<'SQL'
ALTER TABLE preview_fact ADD COLUMN note text STORAGE PLAIN CHECK (octet_length(note) <= 32);
ALTER TABLE preview_fact ADD COLUMN metric integer;
UPDATE preview_fact SET note = 'gamma', label = 'žluťoučký' WHERE id = 3;
UPDATE preview_fact SET metric = 10 WHERE id IN (1, 2);
SET max_parallel_workers_per_gather = 0;
SET enable_indexscan = off;
SET enable_indexonlyscan = off;
SET enable_bitmapscan = off;
SET enable_presorted_aggregate = off;
SET pg_qi_carrier_lab.enabled = on;
SET pg_qi_carrier_lab.adopt = on;
SELECT count(*) FROM preview_fact WHERE id >= 2;
SHOW pg_qi_carrier_lab.last_adoption;

SET duckdb.force_execution = on;
SELECT count(*) FROM preview_fact;
SET duckdb.force_execution = off;

SELECT count(*) FROM preview_fact WHERE id >= 2;
SHOW pg_qi_carrier_lab.last_adoption;
SELECT count(*) FROM preview_fact;
SHOW pg_qi_carrier_lab.last_adoption;
SET pg_qi_carrier_lab.decline = on;
SELECT count(*) FROM preview_fact WHERE id >= 2;
SHOW pg_qi_carrier_lab.last_adoption;
SET pg_qi_carrier_lab.decline = off;

SET plan_cache_mode = force_custom_plan;
SELECT count(*) FROM preview_fact WHERE id >= $1
\bind 3
\g
SHOW pg_qi_carrier_lab.last_adoption;
SET plan_cache_mode = force_generic_plan;
SELECT count(*) FROM preview_fact WHERE id >= $1
\bind 1
\g
SHOW pg_qi_carrier_lab.last_adoption;

SELECT label FROM preview_fact WHERE id = 2;
SHOW pg_qi_carrier_lab.last_adoption;
SELECT id, note IS NULL FROM preview_fact WHERE id = 3;
SELECT id, note FROM preview_fact WHERE id = 2;
SHOW pg_qi_carrier_lab.last_adoption;
SELECT id, note FROM preview_fact WHERE id = 3;
SHOW pg_qi_carrier_lab.last_adoption;
SELECT count(DISTINCT metric), count(DISTINCT id) FROM preview_fact WHERE id >= $1
\bind 1
\g
SHOW pg_qi_carrier_lab.last_adoption;

BEGIN READ ONLY;
SELECT count(*) FROM preview_fact WHERE id >= 2;
SHOW pg_qi_carrier_lab.last_adoption;
SAVEPOINT after_adoption;
SELECT count(*) FROM preview_fact WHERE id >= 2;
SHOW pg_qi_carrier_lab.last_adoption;
RELEASE SAVEPOINT after_adoption;
COMMIT;
SQL

python3 - "$output/adoption.txt" <<'PY'
import sys
from pathlib import Path

actual = Path(sys.argv[1]).read_text().splitlines()
cold = ("committed=off;physical=off;stopped=off;pg_scans=0;scan_inits=0;"
        "nested=0;native_reads=on;no_shared_xact=off")
adopted = ("committed=on;physical=on;stopped=off;pg_scans=1;scan_inits=1;"
           "nested=1;native_reads=off;no_shared_xact=on")
declined = ("committed=off;physical=on;stopped=on;pg_scans=1;scan_inits=0;"
            "nested=0;native_reads=on;no_shared_xact=on")
expected = ["2", cold, "3", "2", adopted, "3", adopted, "2", declined, "1", adopted,
            "3", adopted, "beta", adopted, "3|f", "2|", adopted,
            "3|gamma", adopted, "1|3", adopted, "2", adopted, "2", cold]
assert [line.split(";sequence=")[0] for line in actual] == expected, (actual, expected)
print("The committed plan opened one audited scan and the declined plan read from the saved native child")
PY

python3 "$module/protocol.py" "$output/socket" | tee "$output/protocol.txt"
