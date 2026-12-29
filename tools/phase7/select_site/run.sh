#!/usr/bin/env bash
set -euo pipefail
dir=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=/dev/null
source "$dir/env.sh"
pg_config="$PREFIX/bin/pg_config"
pgbin="$("$pg_config" --bindir)"
pglib="$("$pg_config" --pkglibdir)"
phase=${1:?choose training, validation or confirmation}
case "$phase" in
    training|validation|confirmation) ;;
    *) printf 'Unknown phase %s\n' "$phase" >&2; exit 2 ;;
esac
mkdir -m 700 "$dir/.phase-$phase"
sha256sum -c "$dir/prepared-binaries.sha256" >"$dir/$phase-inputs.txt"
(cd "$dir" && sha256sum --strict -c prepared-seal.sha256) >>"$dir/$phase-inputs.txt"
(cd "$dir" && sha256sum --strict -c prepared-workload.sha256) >>"$dir/$phase-inputs.txt"
test ! -e "$dir/measurement-progress.jsonl"
if "$pgbin/pg_ctl" -D "$DATA" status >/dev/null 2>&1; then exit 1; fi
if [[ "$phase" == confirmation ]]; then
    sha256sum "$dir/windows.h" "$dir/build_ids.h" "$dir/calibration.json" >"$dir/confirmation-calibration.sha256"
fi
make -C "$dir" PG_CONFIG="$pg_config" -B all > "$dir/$phase-build.log" 2>&1
sha256sum "$pgbin/postgres" "$pglib/"{pg_qi.so,pg_duckdb.so,libduckdb.so} "$dir/qi_measured_site.so" ${MONITOR_BINARY:+"$MONITOR_BINARY"} > "$dir/$phase-binaries.sha256"
(ulimit -v 3145728 && "$pgbin/pg_ctl" -D "$DATA" -l "$dir/$phase-postmaster.log" -w start -o "-k $dir/socket -c listen_addresses= -c max_connections=5 -c superuser_reserved_connections=0 -c max_parallel_workers_per_gather=0 -c shared_preload_libraries=pg_duckdb,$dir/qi_measured_site,pg_qi${MONITOR_SUFFIX:-} ${MONITOR_OPTIONS:-} -c duckdb.enable_external_access=off -c duckdb.autoinstall_known_extensions=off -c duckdb.autoload_known_extensions=off -c autovacuum=off -c duckdb.threads=1 -c duckdb.max_memory=768 -c duckdb.max_temp_directory_size=512MB -c duckdb.max_workers_per_postgres_scan=0")
trap 'status=$?; bash "$dir/stop-sealed.sh" "$pgbin/pg_ctl" "$DATA" "$dir/$phase-postmaster.log" "$dir/$phase-cleanup.log" || status=1; exit "$status"' EXIT
bash "$dir/wait-seal.sh" "$dir/$phase-postmaster.log" ready >"$dir/$phase-seal-ready.txt"
PGQI_BENCH_DATA="$DATA" PYTHONPATH="$QI_SRC/tests/phase7/select_carrier" python3 "$dir/measure.py" "$dir" "${FAMILY:-triple}" "$phase" | tee "$dir/$phase-timings.txt"
if [[ "$phase" == confirmation ]]; then
    sha256sum -c "$dir/confirmation-calibration.sha256" >>"$dir/$phase-inputs.txt"
fi
mv "$dir/samples.json" "$dir/$phase-samples.json"
mv "$dir/native-witness.json" "$dir/$phase-native-witness.json"
mv "$dir/measurement-progress.jsonl" "$dir/$phase-progress.jsonl"
