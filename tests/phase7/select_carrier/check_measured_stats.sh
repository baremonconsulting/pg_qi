#!/usr/bin/env bash
# Functional regression of the actual measured reference site; no timing claim.
set -euo pipefail
umask 077
output=${1:?private output directory is required}
mode=${2:-reference}
case "$mode" in reference|fixture) ;; *) exit 2 ;; esac
config=${PG_CONFIG:?pg_config of the private installed build is required}
root=$(cd "$(dirname "$0")/../../.." && pwd)
site="$root/tools/phase7/select_site"
pgbin=$("$config" --bindir)
lib=$("$config" --pkglibdir)
mkdir -m 700 "$output"
output=$(realpath "$output")
mkdir -m 700 "$output/socket" "$output/include"
trap 'if "$pgbin/pg_ctl" -D "$output/data" status >/dev/null 2>&1; then "$pgbin/pg_ctl" -D "$output/data" -m fast -w stop >>"$output/cleanup.log"; fi' EXIT
cp "$site/"{Makefile,qi_measured_site.c,site_scope.h,site_affinity.h} "$output/"
cp "$site/fixture-windows.h" "$output/windows.h"
cp -R "$root/src/include/pg_qi" "$output/include/"

start_server() {
    local preload=$1 log=$2
    (ulimit -v 3145728 && "$pgbin/pg_ctl" -D "$output/data" -l "$log" -w start \
        -o "-k $output/socket -c listen_addresses= -c max_connections=5 -c superuser_reserved_connections=0 -c max_parallel_workers_per_gather=0 -c autovacuum=off -c track_counts=on -c shared_preload_libraries=$preload -c duckdb.enable_external_access=off -c duckdb.autoinstall_known_extensions=off -c duckdb.autoload_known_extensions=off -c duckdb.threads=1 -c duckdb.max_memory=768 -c duckdb.async_threads=0 -c duckdb.max_workers_per_postgres_scan=0 -c duckdb.max_temp_directory_size=512MB")
}
"$pgbin/initdb" --no-sync --no-locale --encoding=UTF8 --auth=trust -D "$output/data" >"$output/initdb.log"
if [[ $mode == fixture ]]; then
    start_server pg_duckdb,pg_qi "$output/setup-postmaster.log"
    "$pgbin/psql" -XAtq -h "$output/socket" -v ON_ERROR_STOP=1 -f "$site/comparison-heap.sql" postgres >"$output/setup.log" 2>&1
    bash "$root/tests/phase7/select_carrier/seal_measured_fixture.sh" "$output/socket" "$output/fixture-binding.h" >"$output/fixture-seal.log" 2>&1
    "$pgbin/pg_ctl" -D "$output/data" -m fast -w stop >>"$output/cleanup.log"
    cp "$root/tests/phase7/select_carrier/site_fixture_stats.h" "$output/"
fi

read -r valid_from expires_at < <(python3 -c 'import time; n=int((time.time()-946684800)*1e6); print(n-60000000,n+3600000000)')
build_id() { readelf -n "$1" | awk '/Build ID:/ && !seen++ {print $3}'; }
record_id() {
    local id
    id=$(build_id "$2")
    [[ $id =~ ^[a-f0-9]{16,128}$ ]]
    printf '#define %s "%s"\n' "$1" "$id"
}
{
    record_id SITE_POSTGRES_BUILD "$pgbin/postgres"
    record_id SITE_ROUTER_BUILD "$lib/pg_qi.so"
    record_id SITE_PROVIDER_BUILD "$lib/pg_duckdb.so"
    record_id SITE_ENGINE_BUILD "$lib/libduckdb.so"
    attestation=$(strings "$lib/pg_duckdb.so" | awk '/^pg_duckdb\.local_select\.[0-9]+$/')
    [[ $attestation =~ ^pg_duckdb\.local_select\.[0-9]+$ ]]
    printf '#define SITE_PROVIDER_ATTESTATION "%s"\n' "$attestation"
    printf '#define SITE_VALID_FROM INT64CONST(%s)\n#define SITE_EXPIRES_AT INT64CONST(%s)\n' "$valid_from" "$expires_at"
    if [[ $mode == fixture ]]; then
        printf '#define SITE_FUNCTIONAL_FIXTURE 1\n'
    fi
} >"$output/build_ids.h"
make -C "$output" PG_CONFIG="$config" all >"$output/build.log" 2>&1
sha256sum "$pgbin/postgres" "$lib/"{pg_qi.so,pg_duckdb.so,libduckdb.so} "$output/qi_measured_site.so" >"$output/binaries.sha256"
start_server "pg_duckdb,$output/qi_measured_site,pg_qi" "$output/postmaster.log"
if [[ $mode == reference ]]; then
    "$pgbin/psql" -XAtq -h "$output/socket" -v ON_ERROR_STOP=1 -f "$site/comparison-heap.sql" postgres >"$output/setup.log" 2>&1
fi
paths=$("$pgbin/psql" -XqAt -v ON_ERROR_STOP=1 -h "$output/socket" -f "$site/cache-files.sql" postgres)
while IFS= read -r path; do cat "$output/data/$path" >/dev/null; done <<<"$paths"
(cd "$root" && PYTHONDONTWRITEBYTECODE=1 python3 -m tests.phase7.select_carrier.measured_stats_confidence "$output/socket" "$output/observations.json" "$mode") >"$output/test.log" 2>&1
cat "$output/test.log"
sha256sum -c "$output/binaries.sha256"
