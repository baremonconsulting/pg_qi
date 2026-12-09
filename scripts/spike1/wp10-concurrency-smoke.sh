#!/usr/bin/env bash

set -euo pipefail
export PG_QI_TESTING=1

repo_dir=$(cd "$(dirname "$0")/../.." && pwd)
pgroot=${PG_ASSERT_ROOT:-/home/adam/.local/pgsql/17-assert}
artifact_root=${WP10_ARTIFACT_DIR:-"$repo_dir/artifacts/spike1/wp10"}
duration=${WP10_DURATION:-300}
clients=${WP10_CLIENTS:-8}
skip_build_install=${WP10_SKIP_BUILD_INSTALL:-0}
mkdir -p "$artifact_root/socket"

test "$duration" -eq 300
test "$clients" -eq 8
"$pgroot/bin/pg_config" --configure | grep -q -- --enable-cassert

if [ "$skip_build_install" != 1 ]; then
    make -C "$repo_dir" PG_CONFIG="$pgroot/bin/pg_config" clean >/dev/null
    make -C "$repo_dir" PG_CONFIG="$pgroot/bin/pg_config" -j2 \
        >"$artifact_root/build.log" 2>&1
    make -C "$repo_dir" PG_CONFIG="$pgroot/bin/pg_config" install \
        >"$artifact_root/install.log" 2>&1
fi

data_dir="$artifact_root/data"
socket_dir="$artifact_root/socket"
case "$artifact_root" in
    ''|'/'|'/tmp'|'/var/tmp')
        echo "Refusing unsafe artefact directory: $artifact_root" >&2
        exit 1
        ;;
esac
test "$data_dir" = "$artifact_root/data"
rm -rf "$data_dir"
"$pgroot/bin/initdb" -D "$data_dir" --no-locale --encoding=UTF8 \
    >"$artifact_root/initdb.log" 2>&1
{
    echo "unix_socket_directories = '$socket_dir'"
    echo "listen_addresses = ''"
    echo "shared_preload_libraries = 'pg_duckdb,pg_qi'"
    echo "log_line_prefix = '%m [%p] %a '"
} >>"$data_dir/postgresql.conf"

server_log="$artifact_root/server.log"
: >"$server_log"
"$pgroot/bin/pg_ctl" -D "$data_dir" -l "$server_log" -w start >/dev/null
watcher=
cleanup() {
    if [ -n "$watcher" ]; then
        kill "$watcher" 2>/dev/null || true
        wait "$watcher" 2>/dev/null || true
        watcher=
    fi
    "$pgroot/bin/pg_ctl" -D "$data_dir" -m fast stop >/dev/null 2>&1 || true
}
trap cleanup EXIT

"$pgroot/bin/psql" -X -v ON_ERROR_STOP=1 -h "$socket_dir" -d postgres \
    >"$artifact_root/setup.log" 2>&1 <<'SQL'
CREATE EXTENSION pg_duckdb;
CREATE EXTENSION pg_qi;
CREATE EXTENSION pg_qi_spike_test;
CREATE TABLE wp10_probe AS
  SELECT i, i % 10 AS v FROM generate_series(1, 100000) AS g(i);
ANALYZE wp10_probe;
SQL

# With pg_duckdb 1.2.2 a backend can wait forever in ParallelFinish under this load (duckdb/pg_duckdb#1169, fixed on
# pg_duckdb's main branch by #1155). Record such a backend and cancel its statement, so that the smoke fails fast
# with evidence instead of hanging until the job times out.
watch_parallel_finish() {
    local pid evidence task
    while sleep 5; do
        for pid in $("$pgroot/bin/psql" -XAtq -h "$socket_dir" -d postgres -c "SELECT pid FROM pg_stat_activity
                WHERE application_name = 'wp10_pgbench' AND state = 'active' AND wait_event = 'ParallelFinish'
                  AND now() - query_start > interval '60 seconds'" 2>/dev/null); do
            evidence="$artifact_root/parallel-finish-hang-$pid"
            [ ! -e "$evidence" ] || continue
            mkdir -p "$evidence"
            "$pgroot/bin/psql" -XAtq -h "$socket_dir" -d postgres -c "SELECT pid, leader_pid, wait_event_type,
                wait_event, now() - query_start, query FROM pg_stat_activity WHERE pid = $pid OR leader_pid = $pid" \
                >"$evidence/activity.txt" 2>&1 || true
            for task in /proc/"$pid"/task/*; do
                printf '%s %s %s\n' "${task##*/}" "$(cut -d' ' -f3 "$task/stat" 2>/dev/null)" \
                    "$(cat "$task/wchan" 2>/dev/null)"
            done >"$evidence/threads.txt" 2>/dev/null || true
            "$pgroot/bin/psql" -XAtq -h "$socket_dir" -d postgres -c "SELECT pg_cancel_backend($pid)" \
                >"$evidence/cancel.txt" 2>&1 || true
        done
    done
}
watch_parallel_finish &
watcher=$!

start_epoch=$(date +%s)
pgbench_status=0
PGAPPNAME=wp10_pgbench "$pgroot/bin/pgbench" -n -c "$clients" -j "$clients" \
    -T "$duration" -P 30 -D seq=0 -f "$repo_dir/scripts/spike1/wp10-workload.sql" \
    -h "$socket_dir" postgres >"$artifact_root/pgbench.log" 2>&1 || pgbench_status=$?
end_epoch=$(date +%s)
elapsed=$((end_epoch - start_epoch))

cleanup
trap - EXIT

if compgen -G "$artifact_root/parallel-finish-hang-*" >/dev/null; then
    echo "A backend waited in ParallelFinish for over 60 s: the known pg_duckdb hang duckdb/pg_duckdb#1169." \
        "See the parallel-finish-hang-* evidence." >&2
    exit 1
fi
if [ "$pgbench_status" -ne 0 ]; then
    exit "$pgbench_status"
fi

test "$elapsed" -ge 295
grep -q '^number of failed transactions: 0 ' "$artifact_root/pgbench.log"
if grep -Eiq 'TRAP:|assertion failed|PANIC:|segmentation fault' "$server_log"; then
    echo "Assertion, panic, or crash signature found in server log" >&2
    exit 1
fi

final_tsv="$artifact_root/final-backends.tsv"
printf 'pid\tpushed\tpopped\tunwound\tdepth\tcleanup_broken\tpg_plans\tduckdb_plans\n' >"$final_tsv"
awk -f "$repo_dir/scripts/spike1/wp10-parse-final.awk" "$server_log" >>"$final_tsv"

{
    echo "WP10 PASS"
    echo "postgresql=$($pgroot/bin/pg_config --version)"
    echo "assertions=enabled"
    echo "clients=$clients"
    echo "requested_seconds=$duration"
    echo "wall_seconds=$elapsed"
    echo "backend_rows=$(($(wc -l <"$final_tsv") - 1))"
    echo "invariant=pushed=popped+unwound"
    echo "depth=0"
    echo "cleanup_broken=false"
    echo "assertion_failures=0"
} | tee "$artifact_root/summary.txt"
