#!/usr/bin/env bash

set -euo pipefail
export PG_QI_TESTING=1

repo_dir=$(cd "$(dirname "$0")/../.." && pwd)
pgroot=${PG_ASSERT_ROOT:-/home/adam/.local/pgsql/17-assert}
artifact_root=${WP10_ARTIFACT_DIR:-"$repo_dir/artifacts/spike1/wp10"}
duration=${WP10_DURATION:-300}
clients=${WP10_CLIENTS:-8}
skip_build_install=${WP10_SKIP_BUILD_INSTALL:-0}

test "$duration" -eq 300
test "$clients" -eq 8
"$pgroot/bin/pg_config" --configure | grep -q -- --enable-cassert

mkdir -p -- "$artifact_root"
artifact_root=$(cd -- "$artifact_root" && pwd -P)
case "$artifact_root" in
    /|/tmp|/var/tmp)
        echo "Refusing unsafe artefact directory: $artifact_root" >&2
        exit 1
        ;;
esac
run_dir=$(mktemp -d "$artifact_root/run.XXXXXXXX")
printf 'WP10 evidence directory: %s\n' "$run_dir"

if [ "$skip_build_install" != 1 ]; then
    make -C "$repo_dir" PG_CONFIG="$pgroot/bin/pg_config" clean >/dev/null
    make -C "$repo_dir" PG_CONFIG="$pgroot/bin/pg_config" -j2 \
        >"$run_dir/build.log" 2>&1
    make -C "$repo_dir" PG_CONFIG="$pgroot/bin/pg_config" install \
        >"$run_dir/install.log" 2>&1
fi

data_dir="$run_dir/data"
"$pgroot/bin/initdb" -D "$data_dir" --no-locale --encoding=UTF8 \
    >"$run_dir/initdb.log" 2>&1
# Keep the Unix socket path short even when the evidence root is deeply nested.
socket_dir=$(mktemp -d /tmp/wp10.XXXXXXXX)
server_log="$run_dir/server.log"
controller_log="$run_dir/pg-ctl.log"
watchdog_log="$run_dir/watchdog.log"
stop_file="$run_dir/watchdog.stop"
signature_file="$run_dir/parallel-finish-detected.txt"
watcher=

stop_watchdog() {
    local remaining watcher_status=0 result=0
    [ -n "$watcher" ] || return 0
    if ! : >"$stop_file"; then
        echo "Could not request watchdog shutdown" >&2
        result=1
    fi
    # In-flight watchdog commands have their own time limits. Give them time
    # to finish recording evidence before forcibly stopping the shell.
    for ((remaining = 25; remaining > 0; remaining--)); do
        kill -0 "$watcher" 2>/dev/null || break
        sleep 1
    done
    if kill -0 "$watcher" 2>/dev/null; then
        echo "Watchdog did not stop within 25 seconds" >>"$watchdog_log"
        kill -KILL "$watcher" 2>/dev/null || true
        result=1
    fi
    wait "$watcher" || watcher_status=$?
    if [ "$watcher_status" -ne 0 ]; then
        printf 'Watchdog exited with status %s\n' "$watcher_status" >>"$watchdog_log"
        result=1
    fi
    watcher=
    if [ "$result" -ne 0 ]; then
        echo "ParallelFinish watchdog failed. See $watchdog_log." >&2
    fi
    return "$result"
}

cleanup() {
    local result=0
    stop_watchdog || result=1
    if [ -f "$data_dir/postmaster.pid" ]; then
        if ! timeout --kill-after=2s 32s "$pgroot/bin/pg_ctl" \
                -D "$data_dir" -m fast -w -t 30 stop >>"$controller_log" 2>&1; then
            echo "PostgreSQL fast shutdown failed. See $controller_log." >&2
            result=1
            if [ -f "$data_dir/postmaster.pid" ] &&
                    ! timeout --kill-after=2s 17s "$pgroot/bin/pg_ctl" \
                        -D "$data_dir" -m immediate -w -t 15 stop >>"$controller_log" 2>&1; then
                echo "PostgreSQL immediate shutdown failed. See $controller_log." >&2
            fi
        fi
    fi
    if ! rmdir -- "$socket_dir" >>"$controller_log" 2>&1; then
        echo "Could not remove the smoke socket directory. See $controller_log." >&2
        result=1
    fi
    return "$result"
}

on_exit() {
    local status=$?
    if ! cleanup && [ "$status" -eq 0 ]; then
        status=1
    fi
    exit "$status"
}
trap on_exit EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

{
    echo "unix_socket_directories = '$socket_dir'"
    echo "listen_addresses = ''"
    echo "shared_preload_libraries = 'pg_duckdb,pg_qi'"
    echo "log_line_prefix = '%m [%p] %a '"
} >>"$data_dir/postgresql.conf"

if ! timeout --kill-after=2s 62s "$pgroot/bin/pg_ctl" -D "$data_dir" \
        -l "$server_log" -w -t 60 start >"$controller_log" 2>&1; then
    echo "PostgreSQL startup failed. See $controller_log and $server_log." >&2
    exit 1
fi

"$pgroot/bin/psql" -X -v ON_ERROR_STOP=1 -h "$socket_dir" -d postgres \
    >"$run_dir/setup.log" 2>&1 <<'SQL'
CREATE EXTENSION pg_duckdb;
CREATE EXTENSION pg_qi;
CREATE EXTENSION pg_qi_spike_test;
CREATE TABLE wp10_probe AS
  SELECT i, i % 10 AS v FROM generate_series(1, 100000) AS g(i);
ANALYZE wp10_probe;
SQL

parallel_finish_filter="backend_type = 'client backend'
    AND application_name = 'wp10_pgbench' AND state = 'active'
    AND wait_event_type = 'IPC' AND wait_event = 'ParallelFinish'"

watchdog_psql() {
    timeout --kill-after=2s 5s "$pgroot/bin/psql" -XAtq -F '|' -v ON_ERROR_STOP=1 \
        -h "$socket_dir" -d postgres "$@"
}

record_parallel_finish() {
    local pid=$1 backend_start=$2 query_start=$3 observed_seconds=$4 evidence response
    local result=0
    evidence=$(mktemp -d "$run_dir/parallel-finish-$pid.XXXXXXXX")
    printf 'pid=%s\nbackend_start=%s\nquery_start=%s\nobserved_seconds_at_least=%s\n' \
        "$pid" "$backend_start" "$query_start" "$observed_seconds" >"$evidence/observation.txt"

    if ! watchdog_psql -v "pid=$pid" >"$evidence/activity.txt" <<'SQL'
SELECT pid, leader_pid, wait_event_type, wait_event, backend_start, query_start, query
FROM pg_stat_activity WHERE pid = :'pid'::integer OR leader_pid = :'pid'::integer;
SQL
    then
        echo "Could not capture PostgreSQL activity for PID $pid."
        result=1
    fi
    if ! timeout --kill-after=2s 5s ps -L -p "$pid" -o tid= -o state= -o wchan= \
            >"$evidence/threads.txt" 2>&1; then
        echo "Thread snapshot unavailable for PID $pid."
    fi

    # Recheck the wait and both timestamps in the same statement that signals.
    if ! watchdog_psql -v "pid=$pid" -v "started=$backend_start" -v "query=$query_start" \
            >"$evidence/cancel.txt" <<SQL
SELECT pg_cancel_backend(pid)
FROM pg_stat_activity
WHERE $parallel_finish_filter AND pid = :'pid'::integer
  AND backend_start = :'started'::timestamptz AND query_start = :'query'::timestamptz;
SQL
    then
        echo "Could not recheck or signal PID $pid."
        return 1
    fi
    response=$(<"$evidence/cancel.txt")
    case "$response" in
        t|f)
            printf '%s %s\n' "$pid" "${evidence##*/}" >>"$signature_file"
            if [ "$response" = f ]; then
                echo "PostgreSQL did not send the cancellation signal to PID $pid."
                result=1
            fi
            ;;
        '')
            echo "PID $pid no longer matched the sampled wait at recheck."
            ;;
        *)
            echo "Unexpected cancellation result for PID $pid. See $evidence/cancel.txt."
            result=1
            ;;
    esac
    return "$result"
}

watch_parallel_finish() {
    local rows pid backend_start query_start key poll_start poll_end first observed
    local last_poll_end=0
    local -A first_seen=() sampled=()
    while [ ! -e "$stop_file" ]; do
        read -r poll_start _ </proc/uptime
        if ! rows=$(watchdog_psql <<SQL
SELECT pid, backend_start, query_start FROM pg_stat_activity WHERE $parallel_finish_filter;
SQL
        ); then
            echo "Could not sample pg_stat_activity."
            return 1
        fi
        read -r poll_end _ </proc/uptime
        poll_start=${poll_start%%.*}
        poll_end=${poll_end%%.*}
        # A long gap between samples breaks the evidence of a sustained wait.
        # Allow one sleep plus the watchdog SQL command's full time budget.
        if (( poll_end - last_poll_end > 12 )); then
            first_seen=()
        fi
        last_poll_end=$poll_end
        sampled=()
        while IFS='|' read -r pid backend_start query_start; do
            [ ! -e "$stop_file" ] || return 0
            [ -n "$pid" ] || continue
            key="$pid|$backend_start|$query_start"
            sampled[$key]=1
            first=${first_seen[$key]:-$poll_end}
            first_seen[$key]=$first
            # Bracket the SQL samples with monotonic uptime. Subtract a
            # second for whole-second truncation so the test cannot fire early.
            observed=$((poll_start - first - 1))
            if [ "$observed" -ge 60 ]; then
                record_parallel_finish "$pid" "$backend_start" "$query_start" "$observed"
                unset 'first_seen[$key]'
            fi
        done <<<"$rows"
        for key in "${!first_seen[@]}"; do
            if [[ ! ${sampled[$key]+present} ]]; then
                unset 'first_seen[$key]'
            fi
        done
        sleep 5
    done
}
watch_parallel_finish >"$watchdog_log" 2>&1 &
watcher=$!

start_epoch=$(date +%s)
pgbench_status=0
PGAPPNAME=wp10_pgbench timeout --kill-after=5s 360s \
    "$pgroot/bin/pgbench" -n -c "$clients" -j "$clients" \
    -T "$duration" -P 30 -D seq=0 -f "$repo_dir/scripts/spike1/wp10-workload.sql" \
    -h "$socket_dir" postgres >"$run_dir/pgbench.log" 2>&1 || pgbench_status=$?
end_epoch=$(date +%s)
elapsed=$((end_epoch - start_epoch))

status=0
cleanup || status=1
trap - EXIT INT TERM

if [ -s "$signature_file" ]; then
    echo "Observed the IPC/ParallelFinish signature reported in duckdb/pg_duckdb#1169." \
        "See $signature_file and the listed evidence directories." >&2
    status=1
fi
if [ "$elapsed" -lt 295 ] ||
        ! grep -q '^number of failed transactions: 0 ' "$run_dir/pgbench.log"; then
    echo "The pgbench duration or transaction check failed. See $run_dir/pgbench.log." >&2
    status=1
fi
if grep -Eiq 'TRAP:|assertion failed|PANIC:|segmentation fault' "$server_log"; then
    echo "Assertion, panic, or crash signature found in $server_log." >&2
    status=1
fi

final_tsv="$run_dir/final-backends.tsv"
printf 'pid\tpushed\tpopped\tunwound\tdepth\tcleanup_broken\tpg_plans\tduckdb_plans\n' >"$final_tsv"
if ! awk -f "$repo_dir/scripts/spike1/wp10-parse-final.awk" "$server_log" >>"$final_tsv"; then
    echo "pg_qi backend invariants failed or final records were incomplete. See $final_tsv." >&2
    status=1
fi
if [ "$pgbench_status" -ne 0 ]; then
    echo "pgbench exited with status $pgbench_status. See $run_dir/pgbench.log." >&2
    status=$pgbench_status
fi
if [ "$status" -ne 0 ]; then
    exit "$status"
fi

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
} | tee "$run_dir/summary.txt"
