#!/usr/bin/env bash
# Checks that new, reused and reinitialised provider instances select their own confirmed windows.
set -euo pipefail
dir=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=/dev/null
source "$dir/env.sh"
mkdir -m 700 "$dir/.phase-instances"
sha256sum -c "$dir/prepared-binaries.sha256" >"$dir/instances-inputs.txt"
(cd "$dir" && sha256sum --strict -c prepared-seal.sha256) >>"$dir/instances-inputs.txt"
(cd "$dir" && sha256sum --strict -c prepared-workload.sha256) >>"$dir/instances-inputs.txt"
pg_config="$PREFIX/bin/pg_config"
pgbin="$("$pg_config" --bindir)"
pglib="$("$pg_config" --pkglibdir)"
if "$pgbin/pg_ctl" -D "$DATA" status >/dev/null 2>&1; then exit 1; fi
# The confirmation phase built the site from the fitted windows.
sha256sum -c "$dir/confirmation-binaries.sha256" >"$dir/instances-binaries.txt"
sha256sum -c "$dir/confirmation-calibration.sha256" >>"$dir/instances-binaries.txt"
(ulimit -v 3145728 && "$pgbin/pg_ctl" -D "$DATA" -l "$dir/instances-postmaster.log" -w start -o "-k $dir/socket -c listen_addresses= -c max_connections=2 -c superuser_reserved_connections=0 -c max_parallel_workers_per_gather=0 -c shared_preload_libraries=pg_duckdb,$dir/qi_measured_site,pg_qi${MONITOR_SUFFIX:-} ${MONITOR_OPTIONS:-} -c duckdb.enable_external_access=off -c duckdb.autoinstall_known_extensions=off -c duckdb.autoload_known_extensions=off -c autovacuum=off -c duckdb.threads=1 -c duckdb.max_memory=768 -c duckdb.max_temp_directory_size=512MB -c duckdb.max_workers_per_postgres_scan=0")
trap 'status=$?; bash "$dir/stop-sealed.sh" "$pgbin/pg_ctl" "$DATA" "$dir/instances-postmaster.log" "$dir/instances-cleanup.log" || status=1; exit "$status"' EXIT
bash "$dir/wait-seal.sh" "$dir/instances-postmaster.log" ready >"$dir/instances-seal-ready.txt"
paths=$("$pgbin/psql" -XqAt -v ON_ERROR_STOP=1 -h "$dir/socket" -f "$dir/cache-files.sql" postgres)
while IFS= read -r path; do cat "$DATA/$path" >/dev/null; done <<<"$paths"
(cd "$QI_SRC" && PYTHONDONTWRITEBYTECODE=1 python3 -m tests.phase7.select_carrier.qualified_reuse \
    "$dir/socket" "$dir/calibration.json")
