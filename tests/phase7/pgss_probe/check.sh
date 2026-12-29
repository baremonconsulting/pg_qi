#!/usr/bin/env bash
# The exact monitored hook-chain fixture. It proves attribution, not measured benefit.
set -euo pipefail
umask 077
output=${1:?new private test directory}
fixture=${2:-qualified}
case "$fixture" in qualified|stock) ;; *) exit 2 ;; esac
config=${PG_CONFIG:?pg_config of the private installed build}
module=$(cd "$(dirname "$0")" && pwd)
source_root=$(cd "$module/../../.." && pwd)
template="$source_root/tools/phase7/select_site"
pgbin=$("$config" --bindir)
pglib=$("$config" --pkglibdir)
test "$("$config" --version)" = "PostgreSQL 18.7"
mkdir "$output"
output=$(realpath "$output")
mkdir "$output/socket" "$output/unknown"
data="$output/data"
cp "$module/unknown.c" "$output/unknown/"
cat >"$output/unknown/Makefile" <<'MAKE'
MODULES = unknown
PG_CFLAGS += -Werror
PGXS := $(shell $(PG_CONFIG) --pgxs)
include $(PGXS)
MAKE
make -C "$output/unknown" PG_CONFIG="$config" >"$output/unknown/build.log" 2>&1
unknown="$output/unknown/unknown.so"
export PYTHONPATH="$source_root"
export PYTHONDONTWRITEBYTECODE=1

build_id() {
    local id
    id=$(readelf -n "$1" | awk '/Build ID:/ && !seen++ {print $3}')
    [[ $id =~ ^[0-9a-f]{16,128}$ ]]
    printf '%s' "$id"
}

monitor_id=$(build_id "$pglib/pg_stat_statements.so")
sha256sum "$pgbin/postgres" "$pglib/"{pg_qi.so,pg_duckdb.so,libduckdb.so,pg_stat_statements.so} "$unknown" >"$output/binaries.sha256"
read -r begin end < <(python3 -c 'import time; n=int((time.time()-946684800)*1e6); print(n-60000000,n+12*3600*1000000)')

build_site() {
    local track=$1 planning=$2 id=$3 destination=$4
    mkdir "$destination" "$destination/include"
    cp "$template/"{Makefile,qi_measured_site.c,site_scope.h,site_affinity.h} "$destination/"
    cp "$template/fixture-windows.h" "$destination/windows.h"
    cp "$source_root/tests/phase7/select_carrier/site_fixture_stats.h" "$destination/"
    cp "$output/fixture-binding.h" "$destination/"
    cp -R "$source_root/src/include/pg_qi" "$destination/include/"
    {
        printf '#define SITE_POSTGRES_BUILD "%s"\n' "$(build_id "$pgbin/postgres")"
        printf '#define SITE_ROUTER_BUILD "%s"\n' "$(build_id "$pglib/pg_qi.so")"
        printf '#define SITE_PROVIDER_BUILD "%s"\n' "$(build_id "$pglib/pg_duckdb.so")"
        printf '#define SITE_ENGINE_BUILD "%s"\n' "$(build_id "$pglib/libduckdb.so")"
        printf '#define SITE_PROVIDER_ATTESTATION "%s"\n' "$(strings "$pglib/pg_duckdb.so" | awk '/^pg_duckdb\.local_select\.[0-9]+$/')"
        printf '#define SITE_VALID_FROM INT64CONST(%s)\n#define SITE_EXPIRES_AT INT64CONST(%s)\n' "$begin" "$end"
        printf '#define SITE_PGSS_BUILD "%s"\n#define SITE_MONITOR_PROFILE QI_MONITOR_PGSS_%s_%s\n' "$id" "${track^^}" "${planning^^}"
        printf '#define SITE_FUNCTIONAL_FIXTURE 1\n'
    } >"$destination/build_ids.h"
    make -C "$destination" PG_CONFIG="$config" >"$destination/build.log" 2>&1
    sha256sum "$destination/qi_measured_site.so" >"$destination/binaries.sha256"
}

start() {
    local name=$1 preload=$2 track=$3 planning=$4
    test ! -e "$data/postmaster.pid"
    (
        if [[ ${QI_SELECT_ADDRESS_BASELINE:-} != postmaster ]]; then ulimit -v 3145728; fi
        "$pgbin/pg_ctl" -D "$data" -w -l "$output/$name-postmaster.log" start \
        -o "-k $output/socket -c listen_addresses= -c max_connections=5 -c superuser_reserved_connections=0 -c max_parallel_workers_per_gather=0 -c shared_preload_libraries=$preload -c duckdb.enable_external_access=off -c duckdb.autoinstall_known_extensions=off -c duckdb.autoload_known_extensions=off -c autovacuum=off -c duckdb.threads=1 -c duckdb.max_memory=768 -c duckdb.max_temp_directory_size=512MB -c duckdb.max_workers_per_postgres_scan=0 -c compute_query_id=on -c pg_stat_statements.track=$track -c pg_stat_statements.track_planning=$planning -c pg_stat_statements.track_utility=on -c pg_stat_statements.max=5000 -c log_min_messages=debug1")
}

stop() {
    "$pgbin/pg_ctl" -D "$data" -m fast -w stop >>"$output/cleanup.log"
}

"$pgbin/initdb" --no-sync --no-locale --encoding=UTF8 --auth=trust -D "$data" >"$output/initdb.log"
# Let the reload test change the effective setting through the configuration.
printf '\npg_stat_statements.save=on\n' >>"$data/postgresql.conf"
trap 'if "$pgbin/pg_ctl" -D "$data" status >/dev/null 2>&1; then stop; fi' EXIT
start setup pg_duckdb,pg_qi,pg_stat_statements top off
"$pgbin/psql" -XqAt -v ON_ERROR_STOP=1 -h "$output/socket" postgres \
    -f "$template/comparison-heap.sql" -c 'CREATE EXTENSION pg_stat_statements' >"$output/setup.log" 2>&1
if [[ "$fixture" == qualified && ${QI_SELECT_ADDRESS_BASELINE:-} != postmaster ]]; then
    # This is functional attribution on a verified immutable fixture, not a measured site claim.
    bash "$source_root/tests/phase7/select_carrier/seal_measured_fixture.sh" \
        "$output/socket" "$output/fixture-binding.h" >"$output/fixture-seal.log" 2>&1
fi
stop

if [[ "$fixture" == stock ]]; then
    start stock pg_duckdb,pg_qi,pg_stat_statements top off
    python3 -m tests.phase7.pgss_probe.observe "$output/socket" --expect-native --repeats 1 >"$output/stock.json"
    if grep -F 'pg_qi pg_stat_statements hooks verified' "$output/stock-postmaster.log"; then exit 1; fi
    stop
    sha256sum -c "$output/binaries.sha256"
    printf 'PGSS stock native accounting PASS\n' | tee "$output/result.txt"
    exit 0
fi

if [[ ${QI_SELECT_ADDRESS_BASELINE:-} == postmaster ]]; then
    start asan pg_duckdb,pg_qi,pg_stat_statements top off
    python3 -m tests.phase7.pgss_probe.observe "$output/socket" --expect-native --repeats 1 >"$output/asan.json"
    grep -F 'pg_qi pg_stat_statements hooks verified' "$output/asan-postmaster.log"
    stop
    sha256sum -c "$output/binaries.sha256"
    printf 'PGSS native accounting PASS (address-sanitized no-site chain)\n' | tee "$output/result.txt"
    exit 0
fi

for track in top all; do
    for planning in off on; do
        name="$track-$planning"
        site="$output/$name/qi_measured_site"
        build_site "$track" "$planning" "$monitor_id" "$output/$name"
        start "$name" "pg_duckdb,$site,pg_qi,pg_stat_statements" "$track" "$planning"
        args=(--track "$track")
        if [[ "$planning" == on ]]; then args+=(--planning); fi
        python3 -m tests.phase7.pgss_probe.observe "$output/socket" "${args[@]}" >"$output/$name/attribution.json"
        controls_args=("${args[@]}" --unknown-library "$unknown" --server-log "$output/$name-postmaster.log")
        if [[ "$name" == top-off ]]; then controls_args+=(--reload-save); fi
        python3 -m tests.phase7.pgss_probe.controls "$output/socket" "${controls_args[@]}" >"$output/$name/controls.json"
        grep -F 'pg_qi pg_stat_statements hooks verified' "$output/$name-postmaster.log"
        stop
    done
done

site="$output/top-off/qi_measured_site"
build_site top off "0000000000000000" "$output/wrong-build"
for scenario in before-provider before-router after-provider unknown-inner unknown-outer wrong-build; do
    case "$scenario" in
        before-provider) preload="pg_stat_statements,pg_duckdb,$site,pg_qi" ;;
        before-router) preload="pg_duckdb,$site,pg_stat_statements,pg_qi" ;;
        after-provider) preload="pg_duckdb,pg_stat_statements,$site,pg_qi" ;;
        unknown-inner) preload="pg_duckdb,$unknown,$site,pg_qi,pg_stat_statements" ;;
        unknown-outer) preload="pg_duckdb,$site,pg_qi,pg_stat_statements,$unknown" ;;
        wrong-build) preload="pg_duckdb,$output/wrong-build/qi_measured_site,pg_qi,pg_stat_statements" ;;
    esac
    start "$scenario" "$preload" top off
    python3 -m tests.phase7.pgss_probe.observe "$output/socket" --expect-native --repeats 1 >"$output/$scenario.json"
    stop
done
sha256sum -c "$output/binaries.sha256"
printf 'PGSS fixture PASS (four profiles, attribution, native refusal, nested accounting and cancellation)\n' | tee "$output/result.txt"
