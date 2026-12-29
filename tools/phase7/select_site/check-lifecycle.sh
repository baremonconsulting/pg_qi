#!/usr/bin/env bash
# Runs the provider instance lifecycle controls on the measured binaries with the fixture windows.
set -euo pipefail
dir=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=/dev/null
source "$dir/env.sh"
mkdir -m 700 "$dir/.phase-lifecycle"
sha256sum -c "$dir/prepared-binaries.sha256" >"$dir/lifecycle-inputs.txt"
(cd "$dir" && sha256sum --strict -c prepared-seal.sha256) >>"$dir/lifecycle-inputs.txt"
(cd "$dir" && sha256sum --strict -c prepared-workload.sha256) >>"$dir/lifecycle-inputs.txt"
pg_config="$PREFIX/bin/pg_config"
pgbin="$("$pg_config" --bindir)"
pglib="$("$pg_config" --pkglibdir)"
if "$pgbin/pg_ctl" -D "$DATA" status >/dev/null 2>&1; then exit 1; fi
cmp "$dir/fixture-windows.h" "$dir/windows.h"
make -C "$dir" PG_CONFIG="$pg_config" -B all >"$dir/lifecycle-build.log" 2>&1
sha256sum "$pgbin/postgres" "$pglib/"{pg_qi.so,pg_duckdb.so,libduckdb.so} "$dir/qi_measured_site.so" ${MONITOR_BINARY:+"$MONITOR_BINARY"} >"$dir/lifecycle-binaries.sha256"
log="$dir/lifecycle-postmaster.log"
(ulimit -v 3145728 && "$pgbin/pg_ctl" -D "$DATA" -l "$log" -w start -o "-k $dir/socket -c listen_addresses= -c max_connections=2 -c superuser_reserved_connections=0 -c max_parallel_workers_per_gather=0 -c shared_preload_libraries=pg_duckdb,$dir/qi_measured_site,pg_qi${MONITOR_SUFFIX:-} ${MONITOR_OPTIONS:-} -c duckdb.enable_external_access=off -c duckdb.autoinstall_known_extensions=off -c duckdb.autoload_known_extensions=off -c autovacuum=off -c duckdb.threads=1 -c duckdb.max_memory=768 -c duckdb.max_temp_directory_size=512MB -c duckdb.max_workers_per_postgres_scan=0")
trap 'status=$?; bash "$dir/stop-sealed.sh" "$pgbin/pg_ctl" "$DATA" "$log" "$dir/lifecycle-cleanup.log" || status=1; exit "$status"' EXIT
bash "$dir/wait-seal.sh" "$log" ready >"$dir/lifecycle-seal-ready.txt"
paths=$("$pgbin/psql" -XqAt -v ON_ERROR_STOP=1 -h "$dir/socket" -f "$dir/cache-files.sql" postgres)
while IFS= read -r path; do cat "$DATA/$path" >/dev/null; done <<<"$paths"
# Each run opens a new backend per iteration and fails if any backend ends abnormally.
for mode in constant replace native; do
    (cd "$QI_SRC" && PYTHONDONTWRITEBYTECODE=1 python3 -m tests.phase7.select_carrier.qualified_instance_exit \
        "$dir/socket" "${PGQI_LIFECYCLE_ITERATIONS:-30}" "$mode" "$log" "${FAMILY:-triple}")
done
