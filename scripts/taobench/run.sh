#!/usr/bin/env bash
set -euo pipefail
umask 077

if [[ $# -ne 9 ]]; then
    echo "Usage: run.sh WORKSPACE NEW_RESULTS a|o EDGES WORKERS REQUESTS WARMUP ROUNDS smoke|timed" >&2
    exit 2
fi
scripts=$(cd "$(dirname "$0")" && pwd)
workspace=$(realpath "$1")
results=$(realpath -m "$2")
profile=$3
edges=$4
workers=$5
requests=$6
warmup=$7
rounds=$8
purpose=$9
case "$profile" in
    a) config=$workspace/profiles/workloads/workload_a.json ;;
    o) config=$workspace/upstream/src/workload_o.json ;;
    *) echo "Unknown profile $profile" >&2; exit 2 ;;
esac
case "$purpose" in
    smoke) [[ $workers == 1 && $rounds == 1 ]] ;;
    timed) ;;
    *) echo "Unknown run purpose $purpose" >&2; exit 2 ;;
esac
for number in "$edges" "$workers" "$requests" "$rounds"; do [[ $number =~ ^[1-9][0-9]{0,8}$ ]]; done
[[ $warmup =~ ^(0|[1-9][0-9]{0,6})$ ]]
((edges <= 165000000 && workers <= 32 && rounds <= 12 &&
    workers * (requests + warmup) <= 2400000))

pg_config=${PG_CONFIG:?Set PG_CONFIG to PostgreSQL with pg_qi and pg_duckdb installed}
pgbin=$("$pg_config" --bindir)
pg_lib=$("$pg_config" --pkglibdir)
bench=$workspace/build/taobench
test -x "$bench" && test -r "$config"
mkdir -- "$results"
socket=$(mktemp -d /tmp/pgqi-tao.XXXXXXXX)
data=$results/pgdata
stop_server() {
    if [[ -f $data/postmaster.pid ]]; then
        "$pgbin/pg_ctl" -D "$data" -m fast -w stop >>"$results/control.log" 2>&1
    fi
}
cleanup() {
    local rc=$?
    stop_server || rc=1
    rmdir -- "$socket" || rc=1
    printf '%s\n' "$rc" >"$results/exit-status"
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
unset PGHOSTADDR PGDATABASE PGPASSWORD PGPASSFILE PGSERVICE PGSERVICEFILE PGOPTIONS
export PGHOST=$socket PGPORT=5432 PGUSER=$(id -un)
export LC_ALL=C PGCLIENTENCODING=UTF8 PYTHONDONTWRITEBYTECODE=1
psql=("$pgbin/psql" -X -qAt -v ON_ERROR_STOP=1)
sql() { "${psql[@]}" -d "$1" -c "$2"; }
free_disk() { df -B1 --output=avail "$results" | awk 'NR == 2 {print $1}'; }

reserve=$((192 * 1024 * 1024))
projected=$((edges * 1200))
available=$(free_disk)
((available >= 2 * projected + reserve)) || {
    echo "Insufficient space for the estimated template, clone and WAL" >&2
    exit 1
}
{
    date -u
    uname -srmo
    nproc
    free -b
    printf 'profile=%s\nedges=%s\nworkers=%s\nrequests=%s\nwarmup=%s\nrounds=%s\npurpose=%s\n' \
        "$profile" "$edges" "$workers" "$requests" "$warmup" "$rounds" "$purpose"
    printf 'available_bytes=%s\nestimated_table_bytes=%s\nreserved_bytes=%s\n' \
        "$available" "$projected" "$reserve"
    "$pg_config" --version
    "$pg_config" --configure
    sha256sum "$pgbin/postgres" "$pg_lib"/{pg_qi,pg_duckdb,libduckdb}.so "$config" "$bench"
    sha256sum "$scripts"/{build.sh,run.sh,evidence.py,wire_probe.py,schema.sql,postgres.patch,overlay/*}
    if command -v dpkg-query >/dev/null; then
        dpkg-query -W libpq5 libpq-dev 2>/dev/null || true
    fi
    cat "$workspace/build-identity.txt"
} >"$results/identity.txt"
ldd "$bench" >"$results/client-libraries.txt"
if [[ -n ${TAOBENCH_PLATFORM_SHA256:-} ]]; then
    sha256sum -c "$TAOBENCH_PLATFORM_SHA256" >"$results/platform-sha256-check.txt"
fi

"$pgbin/initdb" -D "$data" --no-sync --auth=trust --no-locale --encoding=UTF8 >"$results/initdb.log"
connections=$((workers > 2 ? workers + 2 : 4))
cat >>"$data/postgresql.conf" <<CONF
listen_addresses = ''
port = 5432
unix_socket_directories = '$socket'
max_connections = $connections
shared_buffers = '128MB'
min_wal_size = '32MB'
max_wal_size = '64MB'
autovacuum = off
jit = off
max_parallel_workers_per_gather = 0
log_line_prefix = '%m [%p] %a %e '
log_error_verbosity = verbose
log_checkpoints = on
log_temp_files = 0
CONF

start_server() {
    local mode=$1 evidence=$2 postmaster library module
    local postgres_sha running_sha options='-c shared_preload_libraries='
    test ! -f "$data/postmaster.pid"
    if [[ $mode != postgresql ]]; then
        options='-c shared_preload_libraries=pg_duckdb,pg_qi'
        options+=" -c pg_qi.routing_mode=$mode -c duckdb.force_execution=off"
        options+=' -c duckdb.enable_external_access=off -c duckdb.autoinstall_known_extensions=off -c duckdb.autoload_known_extensions=off'
        options+=' -c duckdb.threads=1 -c duckdb.max_memory=768 -c duckdb.max_temp_directory_size=512MB -c duckdb.max_workers_per_postgres_scan=0'
    fi
    (
        ulimit -v 3145728
        export LD_LIBRARY_PATH="$pg_lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
        "$pgbin/pg_ctl" -D "$data" -l "$evidence/server.log" -w start -o "$options" >>"$results/control.log"
    )
    postmaster=$(sed -n '1p' "$data/postmaster.pid")
    postgres_sha=$(sha256sum "$pgbin/postgres" | cut -d' ' -f1)
    running_sha=$(sha256sum "/proc/$postmaster/exe" | cut -d' ' -f1)
    test "$postgres_sha" = "$running_sha"
    printf '%s\t%s\t%s\n' "$mode" "$postmaster" "$running_sha" >"$evidence/runtime-postmaster.tsv"
    awk '$NF ~ /\/(libduckdb\.so|pg_duckdb\.so|pg_qi\.so)$/ {print $NF}' "/proc/$postmaster/maps" |
        sort -u >"$evidence/runtime-modules.txt"
    while IFS= read -r library; do
        sha256sum "$library"
    done <"$evidence/runtime-modules.txt" >"$evidence/runtime-modules.sha256"
    if [[ $mode == postgresql ]]; then
        test ! -s "$evidence/runtime-modules.sha256"
    else
        for module in libduckdb.so pg_duckdb.so pg_qi.so; do
            grep -Fx "$(sha256sum "$pg_lib/$module")" "$evidence/runtime-modules.sha256" >/dev/null
        done
        test "$(sql postgres 'SHOW pg_qi.routing_mode')" = "$mode"
        test "$(sql postgres 'SHOW pg_qi.qualified_evidence_version')" = 1
        test "$(sql postgres 'SHOW duckdb.force_execution')" = off
    fi
    sql postgres "SELECT name, setting, unit FROM pg_settings WHERE name IN (
       'server_version','shared_buffers','max_connections','duckdb.max_memory',
       'duckdb.max_temp_directory_size','port','autovacuum') ORDER BY 1" >"$evidence/runtime-settings.tsv"
}

clone() { sql postgres "CREATE DATABASE taobench_arm TEMPLATE taobench_base STRATEGY FILE_COPY"; }
drop() { sql postgres "DROP DATABASE taobench_arm"; }
snapshot() {
    sql "$1" "COPY (SELECT * FROM objects ORDER BY id) TO STDOUT WITH (FORMAT binary)" | sha256sum
    sql "$1" "COPY (SELECT * FROM edges ORDER BY id1,id2,type) TO STDOUT WITH (FORMAT binary)" | sha256sum
}
background_stats() {
    sql postgres "SELECT to_jsonb(b) FROM pg_stat_bgwriter b"
    sql postgres "SELECT to_jsonb(c) FROM pg_stat_checkpointer c"
}
database_stats() {
    sql taobench_arm "SELECT tup_inserted,tup_updated,tup_deleted,xact_commit,xact_rollback,blks_read,blks_hit,deadlocks,temp_files,temp_bytes
      FROM pg_stat_database WHERE datname = current_database()"
}

mkdir "$results/base-runtime"
start_server postgresql "$results/base-runtime"
sql postgres "CREATE DATABASE taobench_base"
"${psql[@]}" -d taobench_base -f "$scripts/schema.sql"
loaders=$workers
((loaders <= 4)) || loaders=4
/usr/bin/time -f '%e %U %S %M' -o "$results/load-resources.txt" \
    "$bench" -db yugabytedb -c "$config" -load -load-threads "$loaders" \
    -property yugabytedb.string='dbname=taobench_base application_name=taobench-load' \
    -property write_batch_size=1024 -n "$edges" >"$results/load.log" 2>&1
grep -qx 'Number of failed batch inserts: 0' "$results/load.log"
test "$(sql taobench_base "SELECT count(*) FROM edges")" -eq "$edges"
test "$(sql taobench_base "SELECT count(*) FROM objects")" -eq "$((2 * edges))"
sql taobench_base "VACUUM (ANALYZE) objects, edges"
sql postgres "CHECKPOINT"
{
    sql taobench_base "SELECT relname, pg_relation_size(oid), pg_indexes_size(oid),
          pg_total_relation_size(oid) FROM pg_class WHERE relname IN ('objects','edges') ORDER BY 1"
    sql taobench_base "SELECT current_database(), pg_database_size(current_database())"
    du -s --block-size=1 "$data/pg_wal"
} >"$results/dataset.tsv"
db_bytes=$(sql taobench_base "SELECT pg_database_size(current_database())")
available=$(free_disk)
printf 'postload_available_bytes=%s\nlive_database_bytes=%s\n' "$available" "$db_bytes" >>"$results/identity.txt"
((available >= db_bytes + reserve)) || exit 1

trace=$results/requests.trace
printf '%s,0,1\n' "$workers" >"$results/experiment.txt"
/usr/bin/time -f '%e %U %S %M' -o "$results/capture-resources.txt" \
    "$bench" -db yugabytedb -c "$config" -run -load-threads 1 -e "$results/experiment.txt" \
    -property yugabytedb.string='dbname=taobench_base application_name=taobench-capture' \
    -property read_batch_size=8192 -property "pgqi.capture=$trace" \
    -property "pgqi.edges=$edges" -property "pgqi.requests=$requests" \
    -property "pgqi.warmup_requests=$warmup" >"$results/capture.log" 2>&1
sha256sum "$trace" >"$trace.sha256"
test "$(sql taobench_base "SELECT count(*) FROM edges")" -eq "$edges"
snapshot taobench_base >"$results/base-content.sha256"

if [[ $purpose == smoke ]]; then
    clone
    printf '1,0,3\n' >"$results/original-experiment.txt"
    "$bench" -db yugabytedb -c "$config" -run -load-threads 1 -e "$results/original-experiment.txt" \
        -property yugabytedb.string='dbname=taobench_arm application_name=taobench-original' \
        -property read_batch_size=8192 -property pgqi.settle_seconds=0 \
        -property status.interval=1 >"$results/original-run.log" 2>&1
    grep -q '^Throughput excluding warmup: ' "$results/original-run.log"
    drop
fi
stop_server

replay() {
    local input=$1 arm=$2 evidence=$3 audit=$4
    local mode=${arm%%-*} sql_form=${arm#*-} route_audit=false options='-c plan_cache_mode=auto'
    mkdir -- "$evidence"
    sha256sum -c "$input.sha256" >"$evidence/trace-check.txt"
    cp "$input.sha256" "$evidence/input.sha256"
    printf '%s\n' "$arm" >"$evidence/arm.txt"
    start_server "$mode" "$evidence"
    clone
    if [[ $input == "$results/probe.trace" ]]; then
        sql taobench_arm "INSERT INTO objects VALUES (-42,17,NULL); INSERT INTO edges VALUES (-42,-43,2,17,NULL)"
    fi
    sql taobench_arm "SELECT relname, pg_relation_filepath(oid), pg_relation_size(oid)
      FROM pg_class WHERE oid IN ('objects'::regclass,'edges'::regclass,'objects_pkey'::regclass,'edges_pkey'::regclass)
      ORDER BY relname" >"$evidence/cache-files.txt"
    printf 'initial_ppm\tbefore_replay_ppm\n' >"$evidence/cache.tsv"
    python3 "$scripts/evidence.py" cache "$data" "$evidence/cache-files.txt" prime >>"$evidence/cache.tsv"
    cat /proc/stat >"$evidence/host-cpu-before.txt"
    background_stats >"$evidence/background-before.jsonl"
    database_stats >"$evidence/database-stats-before.tsv"
    if [[ $audit == true && $mode != postgresql ]]; then
        options+=' -c pg_qi.measure_select_stages=on'
        route_audit=true
    fi
    PGOPTIONS="$options" \
        "$bench" -db yugabytedb -property "yugabytedb.string=dbname=taobench_arm application_name=taobench-$arm" \
        -property "pgqi.read_mode=$sql_form" -property "pgqi.replay=$input" \
        -property "pgqi.output=$evidence" -property "pgqi.audit=$audit" -property "pgqi.serial=$audit" \
        -property "pgqi.audit_routes=$route_audit" >"$evidence/client.log" 2>&1
    background_stats >"$evidence/background-after.jsonl"
    cat /proc/stat >"$evidence/host-cpu-after.txt"
    database_stats >"$evidence/database-stats.tsv"
    python3 "$scripts/evidence.py" cache "$data" "$evidence/cache-files.txt" observe >"$evidence/cache-after-ppm.txt"
    snapshot taobench_arm >"$evidence/final-content.sha256"
    sql taobench_arm "SELECT 'objects', count(*) FROM objects
      UNION ALL SELECT 'edges', count(*) FROM edges" >"$evidence/final-row-counts.tsv"
    drop
    stop_server
    if grep -F 'was terminated by signal' "$evidence/server.log"; then
        return 1
    fi
}

modes=(postgresql off shadow qualified)
arms=(postgresql-prepared off-literal shadow-prepared qualified-literal postgresql-literal off-prepared shadow-literal qualified-prepared)
mkdir "$results/diagnostics" "$results/wire"
python3 "$scripts/evidence.py" probe "$results/probe.trace"
sha256sum "$results/probe.trace" >"$results/probe.trace.sha256"
for arm in "${arms[@]}"; do
    replay "$results/probe.trace" "$arm" "$results/diagnostics/$arm" true
done
python3 "$scripts/evidence.py" diagnostics "$results/diagnostics"
for mode in "${modes[@]}"; do
    mkdir "$results/wire/$mode"
    start_server "$mode" "$results/wire/$mode"
    python3 "$scripts/wire_probe.py" "$socket" "$mode" "$results/wire/$mode.json" "$results/wire/$mode/receipts.json"
    if [[ $purpose == smoke ]]; then
        "$bench" -db yugabytedb -property yugabytedb.string='dbname=taobench_base application_name=taobench-types' \
            -property "pgqi.type_probe=$results/types-$mode.tsv" >"$results/types-$mode.log" 2>&1
    fi
    stop_server
done
if [[ $purpose == smoke ]]; then
    python3 "$scripts/evidence.py" types "$results"
else
    mkdir "$results/matched-correctness"
    for arm in "${arms[@]}"; do
        replay "$trace" "$arm" "$results/matched-correctness/$arm" true
    done
fi

audit=false
[[ $purpose == timed ]] || audit=true
for ((round=0; round<rounds; round++)); do
    mkdir "$results/round-$((round+1))"
    for ((slot=0; slot<${#arms[@]}; slot++)); do
        arm=${arms[(round+slot)%${#arms[@]}]}
        printf '%s\t%s\n' "$((round+1))" "$arm" | tee -a "$results/order.tsv"
        replay "$trace" "$arm" "$results/round-$((round+1))/$arm" "$audit"
    done
done
python3 "$scripts/evidence.py" summary "$results" "$purpose"
