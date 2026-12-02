#!/usr/bin/env bash
set -euo pipefail
umask 077

pg_config=${PG_CONFIG:-pg_config}
pgbin=$("$pg_config" --bindir)
repo=$(cd "$(dirname "$0")/../.." && pwd)
output=$(realpath -m "${1:?new private test directory required}")
mkdir "$output"
data="$output/data"
socket="$output/socket"
mkdir "$socket"

stop_server() {
    if "$pgbin/pg_ctl" -D "$data" status >/dev/null 2>&1; then
        "$pgbin/pg_ctl" -D "$data" -w -m fast stop >>"$output/stop.log" 2>&1
    fi
}
trap stop_server EXIT

"$pgbin/initdb" -D "$data" --no-locale --encoding=UTF8 --auth=trust --no-sync \
    >"$output/init.log" 2>&1
cat >>"$data/postgresql.conf" <<CONF
listen_addresses = ''
port = 55481
unix_socket_directories = '$socket'
shared_preload_libraries = 'pg_qi'
include = 'pg_qi-routing-mode.conf'
CONF

for mode in allowlist bound shadow_p0; do
    printf "pg_qi.routing_mode = '%s'\n" "$mode" >"$data/pg_qi-routing-mode.conf"
    if "$pgbin/pg_ctl" -D "$data" -l "$output/$mode.log" -w start \
        >"$output/$mode-start.log" 2>&1; then
        echo "startup accepted removed routing mode $mode" >&2
        exit 1
    fi
    grep -Fq "invalid value for parameter \"pg_qi.routing_mode\": \"$mode\"" "$output/$mode.log"
done

printf "pg_qi.routing_mode = 'shadow'\n" >"$data/pg_qi-routing-mode.conf"
"$pgbin/pg_ctl" -D "$data" -l "$output/shadow.log" -w start >"$output/shadow-start.log" 2>&1
actual=$("$pgbin/psql" -XAtw -h "$socket" -p 55481 -U "$(id -un)" -d postgres \
    -v ON_ERROR_STOP=1 -c 'SHOW pg_qi.routing_mode')
test "$actual" = shadow
PG_CONFIG="$pg_config" bash "$repo/scripts/beta/check-routing-config.sh" \
    -h "$socket" -p 55481 -U "$(id -un)" -d postgres >"$output/preflight.log" 2>&1

: >"$output/old-session.log"
"$pgbin/psql" -XqAtw -h "$socket" -p 55481 -U "$(id -un)" -d postgres \
    -v ON_ERROR_STOP=1 >"$output/old-session.log" 2>&1 <<'SQL' &
PREPARE previous_connection AS SELECT 1;
SELECT name FROM pg_prepared_statements WHERE name = 'previous_connection';
SELECT pg_sleep(30);
SQL
old_client=$!
for ((attempt=0; attempt<50; attempt++)); do
    if grep -qx 'previous_connection' "$output/old-session.log"; then
        break
    fi
    sleep 0.1
done
grep -qx 'previous_connection' "$output/old-session.log"
stop_server
if wait "$old_client"; then
    echo 'prepared-plan session did not observe the server restart' >&2
    exit 1
fi

"$pgbin/pg_ctl" -D "$data" -l "$output/restart.log" -w start >"$output/restart-start.log" 2>&1
plans=$("$pgbin/psql" -XAtw -h "$socket" -p 55481 -U "$(id -un)" -d postgres \
    -v ON_ERROR_STOP=1 -c "SELECT count(*) FROM pg_prepared_statements WHERE name = 'previous_connection'")
test "$plans" = 0
echo 'routing mode upgrade startup contract PASS'
