#!/usr/bin/env bash

set -euo pipefail

major=${1:?PostgreSQL major version is required}
output=${2:?private output directory is required}
mode=${3:-fixed}
if [[ "$mode" == generated ]]; then
    shift 3
elif [[ "$mode" != fixed ]]; then
    printf 'Unknown differential mode: %s\n' "$mode" >&2
    exit 2
fi
output=$(realpath -m "$output")
pgconfig=${PG_CONFIG:-/usr/lib/postgresql/$major/bin/pg_config}
pgconfig=$(realpath "$pgconfig")
pgbin=$(dirname "$pgconfig")
port=$((55500 + major))
data=$output/data
socket=$output/socket
log=$output/postgresql.log
run=$output/run
libs=$output/libs
extra_options=

if [[ "$mode" == generated ]]; then
    # Explicitly target the new Unix socket, even with libpq defaults inherited
    # from a caller working against another PostgreSQL installation.
    unset PGHOST PGHOSTADDR PGPORT PGDATABASE PGUSER PGSERVICE PGSERVICEFILE PGOPTIONS PGAPPNAME
    unset LD_PRELOAD
    provider_manifest=$(realpath "${PQ94_PROVIDER_MANIFEST:?qualified provider build manifest is required}")
    export PG_QI_BUILD_ID="${PG_QI_BUILD_ID:?exact tested source revision is required}"
    export PG_QI_POSTGRES_BUILD_ID
    PG_QI_POSTGRES_BUILD_ID=$(sed -n 's/^postgres_build_identity=//p' "$provider_manifest")
    [[ $PG_QI_BUILD_ID =~ ^[0-9a-f]{40}$ && $PG_QI_POSTGRES_BUILD_ID =~ ^[0-9a-f]{64}$ ]]
    site=$(printf '%s\n' "$PG_QI_BUILD_ID" "$output" | sha256sum | cut -d' ' -f1)
    extra_options=" -c pg_qi.site_build_id=$site -c max_parallel_workers=4 -c max_worker_processes=8 -c autovacuum=off -c jit=off -c TimeZone=UTC -c duckdb.threads=1 -c duckdb.async_threads=0 -c duckdb.enable_external_access=off -c duckdb.autoinstall_known_extensions=off -c duckdb.autoload_known_extensions=off"
fi

test ! -e "$output"
mkdir -m 0700 "$output"
mkdir -m 0700 "$socket" "$run" "$libs"

make PG_CONFIG="$pgconfig" PG_QI_TESTING=0 clean >/dev/null
make PG_CONFIG="$pgconfig" PG_QI_TESTING=0 -j2 >/dev/null
make -C tests/phase7/witness PG_CONFIG="$pgconfig" clean >/dev/null
make -C tests/phase7/witness PG_CONFIG="$pgconfig" -j2 >/dev/null
make -C tools/phase7 PG_CONFIG="$pgconfig" clean all >/dev/null

cp pg_qi.so "$libs/"
cp tests/phase7/witness/pg_qi_execution_witness.so "$libs/"
chmod 0755 "$libs"/*.so

if strings pg_qi.so | grep -E 'pg_qi_witness|pg_qi_execution_witness' >/dev/null; then
    echo "test-only witness surface leaked into production pg_qi.so" >&2
    exit 1
fi

cleanup() {
    if [[ "$mode" == generated ]]; then
        if [[ -f "$data/postmaster.pid" ]] &&
                ! timeout --kill-after=2s 32s "$pgbin/pg_ctl" -D "$data" -m fast -w -t 30 stop \
                    >>"$output/controller.log" 2>&1; then
            if [[ -f "$data/postmaster.pid" ]]; then
                timeout --kill-after=2s 17s "$pgbin/pg_ctl" -D "$data" -m immediate -w -t 15 stop \
                    >>"$output/controller.log" 2>&1 || true
            fi
            return 1
        fi
    else
        "$pgbin/pg_ctl" -D "$data" -m fast -w stop >/dev/null 2>&1 || true
    fi
}

"$pgbin/initdb" -D "$data" --no-locale --encoding=UTF8 --no-sync >"$output/initdb.log"
trap cleanup EXIT
start_command=("$pgbin/pg_ctl" -D "$data" -l "$log" -o
    "-p $port -k $socket -c listen_addresses= -c shared_preload_libraries=$("$pgconfig" --pkglibdir)/pg_duckdb,$libs/pg_qi_execution_witness,$libs/pg_qi -c duckdb.postgres_role=differential_duckdb_access -c max_connections=20$extra_options"
    -w)
if [[ "$mode" == generated ]]; then
    timeout --kill-after=2s 62s "${start_command[@]}" -t 60 start >>"$output/controller.log" 2>&1
    cluster_id=$(LC_ALL=C "$pgbin/pg_controldata" "$data" |
        awk -F: '/^Database system identifier:/{gsub(/ /,"",$2); print $2}')
    lab_psql=("$pgbin/psql" -XAtw -v ON_ERROR_STOP=1 -h "$socket" -p "$port" -U "$(id -un)" -d postgres)
    site_binding=$("${lab_psql[@]}" <<'SQL'
SELECT system_identifier::text || ':' || pg_catalog.current_setting('pg_qi.site_build_id') || ':' ||
       pg_catalog.current_setting('server_version_num') || ':' ||
       (EXTRACT(EPOCH FROM pg_catalog.pg_postmaster_start_time()) * 1000000)::bigint::text
FROM pg_catalog.pg_control_system();
SQL
)
    IFS=: read -r actual_cluster actual_site version started <<< "$site_binding"
    if [[ ! $cluster_id =~ ^[0-9]+$ || $actual_cluster != "$cluster_id" ||
          $actual_site != "$site" || ! $version =~ ^[0-9]{6}$ ||
          $((version / 10000)) != "$major" || ! $started =~ ^[0-9]+$ ]]; then
        echo 'Disposable PostgreSQL site identity differs' >&2
        exit 1
    fi
    "${lab_psql[@]}" -c 'CREATE ROLE differential_duckdb_access'
    python3 tools/phase7/run_generated_differential.py --pg-config "$pgconfig" \
        --socket "$socket" --port "$port" --user "$(id -un)" \
        --postmaster-pid "$(head -n 1 "$data/postmaster.pid")" \
        --driver "$PWD/tools/phase7/differential-driver" --run-root "$output/generated" \
        --site-binding "$site_binding" --pg-qi-library "$libs/pg_qi.so" \
        --witness-library "$libs/pg_qi_execution_witness.so" \
        --provider-manifest "$provider_manifest" --source-revision "$PG_QI_BUILD_ID" "$@"
    cleanup
    trap - EXIT
    exit 0
fi
"${start_command[@]}" start

"$pgbin/psql" -X -v ON_ERROR_STOP=1 -h "$socket" -p "$port" -d postgres <<'SQL'
CREATE ROLE differential_duckdb_access;
CREATE ROLE differential_reader;
CREATE ROLE pgqi_diagnostic;
GRANT differential_duckdb_access, pgqi_diagnostic TO differential_reader;
CREATE EXTENSION pg_duckdb;
CREATE TABLE witness_fixture(id integer PRIMARY KEY, label text NOT NULL, payload bytea);
INSERT INTO witness_fixture (id, label)
SELECT g, 'v-' || g FROM generate_series(1, 1000) AS g;
UPDATE witness_fixture SET label = 'v-1' || chr(92) || 'path', payload = decode('6162', 'hex') WHERE id = 1;
UPDATE witness_fixture SET label = 'v-1' || repeat(chr(92), 2) || 'path', payload = decode('613632', 'hex') WHERE id = 2;
GRANT SELECT ON witness_fixture TO differential_reader;
CREATE TABLE distinct_report_fixture(
    id integer PRIMARY KEY, bucket integer NOT NULL, item_key integer, account_key integer
);
INSERT INTO distinct_report_fixture
SELECT g, g % 7, NULLIF(g % 113, 0), NULLIF(g % 43, 0)
FROM generate_series(1, 5000) AS g;
ANALYZE distinct_report_fixture;
CREATE FUNCTION witness_nested_spi() RETURNS integer LANGUAGE plpgsql AS $$
BEGIN
  PERFORM count(*) FROM witness_fixture;
  RETURN 1;
END
$$;
SQL

cat >"$output/subject.sql" <<'SQL'
SELECT id, label, (id > 0) AS positive
FROM witness_fixture
ORDER BY id
LIMIT 5
SQL
cat >"$output/concurrent.sql" <<'SQL'
UPDATE witness_fixture SET label = label || '-late' WHERE id = 1;
DELETE FROM witness_fixture WHERE id = 2;
INSERT INTO witness_fixture VALUES (1001, 'inserted-late');
SQL
sql_sha=$(sha256sum "$output/subject.sql" | cut -d' ' -f1)
python3 - "$output/manifest.json" "$sql_sha" <<'PY'
import json, sys
path, digest = sys.argv[1:]
value = {"schema_version": 3, "document_type": "pq31_differential_run",
         "run_id": "pq31-ci", "subject_id": "fixture-five",
         "sql_sha256": digest, "ordered": True,
         "authorization_reference": "PQ-31-CI",
         "arms": ["native", "forced", "shadow"]}
with open(path, "x", encoding="utf-8") as stream:
    json.dump(value, stream, sort_keys=True, separators=(",", ":"))
    stream.write("\n")
PY
chmod 0600 "$output/subject.sql" "$output/concurrent.sql" "$output/manifest.json"

python3 tools/phase7/run_differential.py \
    --driver tools/phase7/differential-driver \
    --conninfo "host=$socket port=$port dbname=postgres user=$USER" \
    --manifest "$output/manifest.json" \
    --sql-file "$output/subject.sql" \
    --concurrent-sql-file "$output/concurrent.sql" \
    --run-root "$run" --deadline-ms 30000

python3 - "$run/result.json" <<'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as stream:
    result = json.load(stream)
assert result["result"] == "PASS", result
assert result["missing_import_control"]["result"] == "PASS", result
PY

python3 tests/phase7/run_live_mutations.py "$output/manifest.json" "$run"

run_case() {
    local name=$1 ordered=$2 expected=$3
    local case_root=$output/case-$name
    local digest rc
    local bindings_args=()
    mkdir -m 0700 "$case_root"
    cat >"$case_root/subject.sql"
    digest=$(sha256sum "$case_root/subject.sql" | cut -d' ' -f1)
    if [[ $# -ge 4 ]]; then
        (umask 077; printf '%s\n' "$4" >"$case_root/bindings.json")
        bindings_args=(--bindings-file "$case_root/bindings.json")
    fi
    python3 - "$case_root/manifest.json" "$name" "$digest" "$ordered" <<'PY'
import hashlib
import json, sys
from pathlib import Path
path, name, digest, ordered = sys.argv[1:]
value = {"schema_version": 3, "document_type": "pq31_differential_run",
         "run_id": "pq31-ci-" + name, "subject_id": name,
         "sql_sha256": digest, "ordered": ordered == "true",
         "authorization_reference": "PQ-31-CI",
         "arms": ["native", "forced", "shadow"]}
bindings = Path(path).with_name("bindings.json")
if bindings.is_file():
    value["bindings_sha256"] = hashlib.sha256(bindings.read_bytes()).hexdigest()
with open(path, "x", encoding="utf-8") as stream:
    json.dump(value, stream, sort_keys=True, separators=(",", ":")); stream.write("\n")
PY
    chmod 0600 "$case_root/subject.sql" "$case_root/manifest.json"
    set +e
    python3 tools/phase7/run_differential.py \
        --driver tools/phase7/differential-driver \
        --conninfo "host=$socket port=$port dbname=postgres user=$USER" \
        --manifest "$case_root/manifest.json" --sql-file "$case_root/subject.sql" \
        --run-root "$case_root" --deadline-ms 30000 "${bindings_args[@]}"
    rc=$?
    set -e
    python3 - "$case_root/result.json" "$expected" "$rc" <<'PY'
import json, sys
result = json.load(open(sys.argv[1], encoding="utf-8"))
expected = sys.argv[2]
if expected == "PASS_OR_FORCE_DECLINED":
    assert (result["result"] == "PASS" or
            (result["result"], result["reason"]) == ("INCONCLUSIVE", "force_declined")), result
else:
    assert result["result"] == expected, result
assert int(sys.argv[3]) == (0 if result["result"] in {"PASS", "ERROR_PARITY"} else 1), result
PY
}

run_case empty true PASS <<'SQL'
SELECT id FROM witness_fixture WHERE false;
SQL
run_case single true PASS <<'SQL'
SELECT id, label FROM witness_fixture ORDER BY id LIMIT 1;
SQL
run_case null-duplicate false PASS <<'SQL'
SELECT NULL::text AS nullable FROM witness_fixture LIMIT 2;
SQL
run_case supported-types true PASS <<'SQL'
SELECT id::int2 AS i2, id::int4 AS i4, id::int8 AS i8, label::text AS txt,
       (id > 0)::bool AS flag
FROM witness_fixture ORDER BY id LIMIT 1;
SQL
run_case bind-cte-pipeline true PASS '[{"oid":23,"value":"17"}]' <<'SQL'
WITH "source" AS (
    SELECT "id", "id" % 7 AS "bucket"
    FROM "witness_fixture"
    WHERE "id" >= $1
), "ranked" AS (
    SELECT "bucket", row_number() OVER (PARTITION BY "bucket" ORDER BY "id") AS "position"
    FROM "source"
), "summary" AS (
    SELECT "bucket", count(*) AS "members", max("position") AS "last_position"
    FROM "ranked"
    GROUP BY "bucket"
)
SELECT "bucket", "members", "last_position" FROM "summary" ORDER BY "bucket";
SQL
sed 's/WHERE "id" >= \$1/& AND ($2 IS NULL OR "id" <= $2)/' \
    "$output/case-bind-cte-pipeline/subject.sql" |
    run_case bind-cte-optional-filter true PASS_OR_FORCE_DECLINED '[{"oid":23,"value":"17"},{"oid":23,"value":null}]'
python3 tests/phase7/paired_distinct_report.py |
    run_case paired-distinct-range true PASS_OR_FORCE_DECLINED '[{"oid":23,"value":"17"},{"oid":23,"value":"2011"}]'
python3 tests/phase7/paired_distinct_report.py |
    run_case paired-distinct-null true PASS_OR_FORCE_DECLINED '[{"oid":23,"value":"17"},{"oid":23,"value":null}]'
run_case bind-volatile-filter true PASS_OR_FORCE_DECLINED '[{"oid":25,"value":"v-17"}]' <<'SQL'
SELECT count(*) FROM witness_fixture WHERE label = $1 AND random() >= 0;
SQL
run_case bind-catalogue-read true PASS_OR_FORCE_DECLINED '[{"oid":26,"value":"0"}]' <<'SQL'
SELECT count(*) FROM pg_catalog.pg_class WHERE oid > $1;
SQL
# The pinned provider preserves the native character descriptor and values.
run_case character-typmod true PASS <<'SQL'
SELECT label::varchar(20) AS vc, label::char(20) AS bp
FROM witness_fixture ORDER BY id LIMIT 1;
SQL
run_case execution-error true INCONCLUSIVE <<'SQL'
SELECT label::integer FROM witness_fixture ORDER BY id LIMIT 1;
SQL

"$pgbin/psql" -X -qAt -h "$socket" -p "$port" -d postgres \
    >"$output/witness-lifecycle.out" 2>"$output/witness-lifecycle.err" <<'SQL'
SET pg_qi_witness.subject_token='aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa';
SET pg_qi_witness.armed=on;
SELECT label::integer FROM witness_fixture ORDER BY id LIMIT 1;
SHOW pg_qi_witness.last_record;
SET pg_qi_witness.armed=off;
SET pg_qi_witness.subject_token='bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb';
SET pg_qi_witness.armed=on;
SELECT 1;
SHOW pg_qi_witness.last_record;
SET pg_qi_witness.armed=off;
SET pg_qi_witness.subject_token='cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc';
SET pg_qi_witness.armed=on;
SELECT witness_nested_spi();
SHOW pg_qi_witness.last_record;
SQL
python3 - "$output/witness-lifecycle.out" <<'PY'
import sys
records = [line for line in open(sys.argv[1], encoding="utf-8") if line.startswith("v=1;")]
assert len(records) == 3, records
values = [dict(field.split("=", 1) for field in record.strip().split(";")) for record in records]
assert [item["status"] for item in values] == ["error", "success", "success"], values
assert [item["token"] for item in values] == ["a" * 64, "b" * 64, "c" * 64], values
assert [int(item["seq"]) for item in values] == list(range(int(values[0]["seq"]),
                                                           int(values[0]["seq"]) + 3)), values
assert values[2]["engine"] == "postgres", values
PY

python3 -m unittest \
    tests.phase7.test_decision_snapshot \
    tests.phase7.test_composite_snapshot \
    tests.phase7.test_witness_record \
    tests.phase7.test_differential_oracle

cleanup
trap - EXIT
