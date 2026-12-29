#!/usr/bin/env bash
# Measures cheap TAO-style point reads by the method and against the limits in point-reads.json, with this directory's
# measured site and confirmed windows for the routed lane. The reads use a new cluster inside this attempt.
set -euo pipefail
dir=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=/dev/null
source "$dir/env.sh"
mkdir -m 700 "$dir/.phase-points"
sha256sum -c "$dir/prepared-binaries.sha256" >"$dir/points-inputs.txt"
(cd "$dir" && sha256sum --strict -c prepared-seal.sha256) >>"$dir/points-inputs.txt"
(cd "$dir" && sha256sum --strict -c prepared-workload.sha256) >>"$dir/points-inputs.txt"
sha256sum -c "$dir/confirmation-binaries.sha256" "$dir/confirmation-calibration.sha256" >>"$dir/points-inputs.txt"
pg_config="$PREFIX/bin/pg_config"
pgbin="$("$pg_config" --bindir)"
pglib="$("$pg_config" --pkglibdir)"
points_root="$dir/points"
options="-c listen_addresses= -c shared_preload_libraries=pg_duckdb,pg_qi${MONITOR_SUFFIX:-} ${MONITOR_OPTIONS:-} -c duckdb.enable_external_access=off -c duckdb.autoinstall_known_extensions=off -c duckdb.autoload_known_extensions=off"
(
    mkdir -p -m 700 "$points_root" "$points_root/socket"
    "$pgbin/initdb" --no-sync --no-locale --encoding=UTF8 --auth=trust -D "$points_root/data" >"$points_root/initdb.log"
    # A small WAL limit lets the load recycle its WAL, so the cluster keeps little more than its tables.
    "$pgbin/pg_ctl" -D "$points_root/data" -l "$points_root/setup-postmaster.log" -w start \
        -o "-k $points_root/socket $options -c max_wal_size=64MB -c min_wal_size=32MB" >/dev/null
    trap '"$pgbin/pg_ctl" -D "$points_root/data" -m fast -w stop >>"$points_root/setup-cleanup.log"' EXIT
    "$pgbin/psql" -XqAt -v ON_ERROR_STOP=1 -h "$points_root/socket" postgres >"$points_root/setup.log" 2>&1 <<'SQL'
CREATE EXTENSION pg_duckdb;
CREATE EXTENSION pg_qi;
CREATE TABLE tao_objects(id bigint PRIMARY KEY, otype integer, version integer, data varchar(150));
INSERT INTO tao_objects
SELECT i, (hashint8(i) & 7)::integer, (hashint8(i * 3) & 255)::integer, md5(i::text) || md5((i * 7)::text)
  FROM generate_series(1, 1000000) AS i;
CREATE TABLE tao_assocs(id1 bigint, atype integer, id2 bigint, atime bigint, data varchar(64),
                        PRIMARY KEY (id1, atype, id2));
INSERT INTO tao_assocs
SELECT (i % 250000) + 1, ((i / 250000) % 4) + 1, i, 1700000000 + (hashint8(i) & 1048575), md5(i::text)
  FROM generate_series(0, 3999999) AS i;
CREATE INDEX tao_assocs_time ON tao_assocs(id1, atype, atime DESC);
VACUUM (FREEZE, ANALYZE) tao_objects, tao_assocs;
SELECT 'tao_objects', count(*), pg_relation_size('tao_objects') FROM tao_objects;
SELECT 'tao_assocs', count(*), pg_relation_size('tao_assocs') FROM tao_assocs;
CHECKPOINT;
SQL
    if [[ -n ${MONITOR_BINARY:-} ]]; then
        "$pgbin/psql" -XqAt -v ON_ERROR_STOP=1 -h "$points_root/socket" postgres \
            -c 'CREATE EXTENSION pg_stat_statements' >>"$points_root/setup.log" 2>&1
    fi
    "$pgbin/pg_ctl" -D "$points_root/data" -m fast -w stop >>"$points_root/setup-cleanup.log"
    trap - EXIT
    cat >"$points_root/manifest.txt" <<'TXT'
Data directory created by tools/phase7/select_site/point-reads.sh for the point reads of point-reads.json.
tao_objects has ids 1..1000000; tao_assocs has 4,000,000 rows, four per (id1, atype) for id1 1..250000 and
atype 1..4, frozen and analysed. setup.log holds the row counts and sizes.
TXT
)
if "$pgbin/pg_ctl" -D "$points_root/data" status >/dev/null 2>&1; then exit 1; fi
sha256sum "$pgbin/postgres" "$pglib/"{pg_qi.so,pg_duckdb.so,libduckdb.so} "$dir/qi_measured_site.so" ${MONITOR_BINARY:+"$MONITOR_BINARY"} \
    >"$dir/points-binaries.sha256"
# The measured site's scope, as run.sh starts the benchmark server.
(ulimit -v 3145728 && "$pgbin/pg_ctl" -D "$points_root/data" -l "$dir/points-postmaster.log" -w start -o "-k $points_root/socket -c listen_addresses= -c max_connections=2 -c superuser_reserved_connections=0 -c max_parallel_workers_per_gather=0 -c shared_preload_libraries=pg_duckdb,$dir/qi_measured_site,pg_qi${MONITOR_SUFFIX:-} ${MONITOR_OPTIONS:-} -c duckdb.enable_external_access=off -c duckdb.autoinstall_known_extensions=off -c duckdb.autoload_known_extensions=off -c autovacuum=off -c duckdb.threads=1 -c duckdb.max_memory=768 -c duckdb.max_temp_directory_size=512MB -c duckdb.max_workers_per_postgres_scan=0")
trap 'status=$?; bash "$dir/stop-sealed.sh" "$pgbin/pg_ctl" "$points_root/data" "$dir/points-postmaster.log" "$dir/points-cleanup.log" || status=1; exit "$status"' EXIT
bash "$dir/wait-seal.sh" "$dir/points-postmaster.log" unavailable >"$dir/points-seal-ready.txt"
PYTHONPATH="$QI_SRC/tests/phase7/select_carrier" python3 "$dir/point-reads.py" "$dir" "$points_root/socket"
