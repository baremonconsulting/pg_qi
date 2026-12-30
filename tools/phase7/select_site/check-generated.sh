#!/usr/bin/env bash
# Generated correctness cases on the same live fitted site as qualification.
set -euo pipefail
umask 077
dir=$(realpath "${1:?completed measurement site}")
revision=${2:?exact source revision}
root=$(cd "$(dirname "$0")/../../.." && pwd)
[[ $revision =~ ^[0-9a-f]{40}$ ]]
# shellcheck source=/dev/null
source "$dir/env.sh"
[[ $(realpath "$QI_SRC") == "$root" ]]
pg_config="$PREFIX/bin/pg_config"
pgbin=$("$pg_config" --bindir)
pglib=$("$pg_config" --pkglibdir)
if "$pgbin/pg_ctl" -D "$DATA" status >/dev/null 2>&1 || [[ -e "$DATA/postmaster.pid" ]]; then exit 1; fi
output="$dir/qualified-generated"
mkdir -m 700 "$output"
cleanup() {
    local status=$?
    trap - EXIT
    if [[ -e "$DATA/postmaster.pid" ]]; then
        bash "$dir/stop-sealed.sh" "$pgbin/pg_ctl" "$DATA" "$output/postmaster.log" "$output/cleanup.log" || status=1
    elif [[ $status == 0 ]]; then
        printf 'The measured postmaster disappeared before cleanup\n' >"$output/cleanup.log"
        status=1
    fi
    printf '%s\n' "$status" >"$output/exit.txt"
    exit "$status"
}
trap cleanup EXIT
[[ -z ${MONITOR_TRACK:-} ]]
sha256sum --strict -c "$dir/prepared-binaries.sha256" "$dir/confirmation-binaries.sha256" >"$output/inputs.log"
(cd "$dir" && sha256sum --strict -c prepared-seal.sha256) >>"$output/inputs.log"
(cd "$dir" && sha256sum --strict -c prepared-workload.sha256) >>"$output/inputs.log"
sha256sum --strict -c "$dir/confirmation-calibration.sha256" >>"$output/inputs.log"
sha256sum "$pgbin/postgres" "$pglib/"{pg_qi.so,pg_duckdb.so,libduckdb.so} "$dir/qi_measured_site.so" >"$output/binaries.sha256"
(ulimit -v 3145728 && "$pgbin/pg_ctl" -D "$DATA" -l "$output/postmaster.log" -w start -o "-k $dir/socket -c listen_addresses= -c max_connections=5 -c superuser_reserved_connections=0 -c max_parallel_workers_per_gather=0 -c shared_preload_libraries=pg_duckdb,$dir/qi_measured_site,pg_qi -c duckdb.enable_external_access=off -c duckdb.autoinstall_known_extensions=off -c duckdb.autoload_known_extensions=off -c autovacuum=off -c duckdb.threads=1 -c duckdb.max_memory=768 -c duckdb.max_temp_directory_size=512MB -c duckdb.max_workers_per_postgres_scan=0")
bash "$dir/wait-seal.sh" "$output/postmaster.log" ready >"$output/seal-ready.txt"
module=tools.phase7.qualified_differential
if [[ "${FAMILY:-triple}" == grouped ]]; then module=tools.phase7.qualified_grouped_differential; fi
(cd "$root" && python3 -m "$module" "$dir" "$DATA" "$revision" "$output")
