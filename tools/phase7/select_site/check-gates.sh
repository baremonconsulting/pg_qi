#!/usr/bin/env bash
# Runs gates.py against the confirmed calibration on the measured binaries.
set -euo pipefail
dir=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=/dev/null
source "$dir/env.sh"
mkdir -m 700 "$dir/.phase-gates"
sha256sum -c "$dir/prepared-binaries.sha256" >"$dir/gates-inputs.txt"
(cd "$dir" && sha256sum --strict -c prepared-seal.sha256) >>"$dir/gates-inputs.txt"
(cd "$dir" && sha256sum --strict -c prepared-workload.sha256) >>"$dir/gates-inputs.txt"
sha256sum -c "$dir/confirmation-binaries.sha256" "$dir/confirmation-calibration.sha256" >>"$dir/gates-inputs.txt"
pg_config="$PREFIX/bin/pg_config"
pgbin="$("$pg_config" --bindir)"
pglib="$("$pg_config" --pkglibdir)"
if "$pgbin/pg_ctl" -D "$DATA" status >/dev/null 2>&1; then exit 1; fi
sha256sum "$pgbin/postgres" "$pglib/"{pg_qi.so,pg_duckdb.so,libduckdb.so} "$dir/qi_measured_site.so" ${MONITOR_BINARY:+"$MONITOR_BINARY"} >"$dir/gates-binaries.sha256"
(ulimit -v 3145728 && "$pgbin/pg_ctl" -D "$DATA" -l "$dir/gates-postmaster.log" -w start -o "-k $dir/socket -c listen_addresses= -c max_connections=5 -c superuser_reserved_connections=0 -c max_parallel_workers_per_gather=0 -c shared_preload_libraries=pg_duckdb,$dir/qi_measured_site,pg_qi${MONITOR_SUFFIX:-} ${MONITOR_OPTIONS:-} -c duckdb.enable_external_access=off -c duckdb.autoinstall_known_extensions=off -c duckdb.autoload_known_extensions=off -c autovacuum=off -c duckdb.threads=1 -c duckdb.max_memory=768 -c duckdb.max_temp_directory_size=512MB -c duckdb.max_workers_per_postgres_scan=0")
trap 'status=$?; bash "$dir/stop-sealed.sh" "$pgbin/pg_ctl" "$DATA" "$dir/gates-postmaster.log" "$dir/gates-cleanup.log" || status=1; exit "$status"' EXIT
bash "$dir/wait-seal.sh" "$dir/gates-postmaster.log" ready >"$dir/gates-seal-ready.txt"
PGQI_BENCH_DATA="$DATA" PGQI_MONITOR_TRACK="${MONITOR_TRACK:-}" \
    PYTHONPATH="$QI_SRC/tests/phase7/select_carrier" python3 "$dir/gates.py" "$dir"
