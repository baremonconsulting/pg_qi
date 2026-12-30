#!/usr/bin/env bash
# Independent positive and negative checks of the fitted site's actual seal.
# All mutations occur on new disposable copies of the stopped measurement heap.
set -euo pipefail
dir=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=/dev/null
source "$dir/env.sh"
mkdir -m 700 "$dir/.phase-seal" "$dir/seal-check" "$dir/ss"
(cd "$dir" && sha256sum --strict -c prepared-seal.sha256) >"$dir/seal-check-inputs.txt"
(cd "$dir" && sha256sum --strict -c prepared-workload.sha256) >>"$dir/seal-check-inputs.txt"
sha256sum --strict -c "$dir/confirmation-binaries.sha256" >>"$dir/seal-check-inputs.txt"
sha256sum --strict -c "$dir/confirmation-calibration.sha256" >>"$dir/seal-check-inputs.txt"
pg_config="$PREFIX/bin/pg_config"
pgbin=$("$pg_config" --bindir)
if "$pgbin/pg_ctl" -D "$DATA" status >/dev/null 2>&1; then exit 1; fi
root="$dir/seal-check"
socket="$dir/ss"
calibration="$dir/calibration.json"
heap=$(python3 - "$dir/seal-binding.json" <<'PY'
import json, sys
print(json.load(open(sys.argv[1]))["relation_path"])
PY
)
sha256sum "$DATA/$heap" >"$root/original-heap.sha256"

start_copy() {
    local copy=$1 module=$2 expected=$3 name=$4
    (ulimit -v 3145728 && "$pgbin/pg_ctl" -D "$copy" -l "$root/$name-postmaster.log" -w start \
        -o "-k $socket -c listen_addresses= -c max_connections=5 -c superuser_reserved_connections=0 -c max_parallel_workers_per_gather=0 -c shared_preload_libraries=pg_duckdb,$module,pg_qi${MONITOR_SUFFIX:-} ${MONITOR_OPTIONS:-} -c duckdb.enable_external_access=off -c duckdb.autoinstall_known_extensions=off -c duckdb.autoload_known_extensions=off -c autovacuum=off -c duckdb.threads=1 -c duckdb.max_memory=768 -c duckdb.max_temp_directory_size=512MB -c duckdb.max_workers_per_postgres_scan=0")
    active_log="$root/$name-postmaster.log"
    trap 'status=$?; bash "$dir/stop-sealed.sh" "$pgbin/pg_ctl" "$active_copy" "$active_log" "$root/cleanup.log" || status=1; exit "$status"' EXIT
    bash "$dir/wait-seal.sh" "$root/$name-postmaster.log" "$expected" >"$root/$name-ready.txt"
    local paths
    paths=$("$pgbin/psql" -XqAt -v ON_ERROR_STOP=1 -h "$socket" -f "$dir/cache-files.sql" postgres)
    while IFS= read -r path; do cat "$copy/$path" >/dev/null; done <<<"$paths"
}

stop_copy() {
    trap - EXIT
    bash "$dir/stop-sealed.sh" "$pgbin/pg_ctl" "$active_copy" "$active_log" "$root/cleanup.log"
}

check() {
    local action=$1 binding=$2 name=$3
    shift 3
    (cd "$QI_SRC" && PYTHONDONTWRITEBYTECODE=1 python3 -m tests.phase7.select_carrier.measured_seal \
        "$socket" "$action" "$binding" "$calibration" "$@") >"$root/$name.json"
}

active_copy="$root/data-change"
cp -a --reflink=auto "$DATA" "$active_copy"
start_copy "$active_copy" "$dir/qi_measured_site" ready data-before
check data "$dir/seal-binding.json" data-change
stop_copy
sha256sum "$active_copy/$heap" >"$root/data-heap.sha256"
[[ $(cut -d' ' -f1 "$root/data-heap.sha256") != $(cut -d' ' -f1 "$root/original-heap.sha256") ]]
start_copy "$active_copy" "$dir/qi_measured_site" unavailable data-restart
check rejected "$dir/seal-binding.json" data-rejected
stop_copy

active_copy="$root/statistics-change"
cp -a --reflink=auto "$DATA" "$active_copy"
start_copy "$active_copy" "$dir/qi_measured_site" ready stats-before
check statistics "$dir/seal-binding.json" stats-change
stop_copy
# Independent verification: the original data bytes are still identical.
sha256sum "$active_copy/$heap" >"$root/stats-heap.sha256"
[[ $(cut -d' ' -f1 "$root/stats-heap.sha256") == $(cut -d' ' -f1 "$root/original-heap.sha256") ]]
start_copy "$active_copy" "$dir/qi_measured_site" unavailable stats-restart
check rejected "$dir/seal-binding.json" stats-rejected

# Independently verify the new statistics with unchanged logical data. Try
# the *old* fitted windows against that new, genuine seal. They must refuse.
new="$root/new-site"
mkdir -m 700 "$new"
cp "$dir/"{Makefile,qi_measured_site.c,site_affinity.h,site_scope.h,site_measurement_seal.h,build_ids.h,windows.h,seal_binding.py,comparison-heap-proof.sql,seal-catalog.sql,seal-identity.sql} "$new/"
cp "$dir/"{family.txt,fixture.sql,grouped_subject.py} "$new/"
cp -R "$dir/include" "$new/"
"$pgbin/psql" -XqAt -v ON_ERROR_STOP=1 -h "$socket" postgres \
    -c 'SET search_path=pg_catalog' -c 'BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY' -f "$new/comparison-heap-proof.sql" \
    -f "$new/seal-catalog.sql" -f "$new/seal-identity.sql" -c COMMIT >"$new/seal-probe.txt"
"$pgbin/psql" -XqAt -v ON_ERROR_STOP=1 -h "$socket" postgres -c CHECKPOINT
stop_copy
python3 "$new/seal_binding.py" "$new" "$active_copy"
make -C "$new" PG_CONFIG="$pg_config" all >"$new/build.log" 2>&1
sha256sum "$new/qi_measured_site.so" "$new/site-binding.h" "$new/seal-binding.json" "$new/windows.h" >"$new/binaries.sha256"
start_copy "$active_copy" "$new/qi_measured_site" ready new-seal
check different-seal "$new/seal-binding.json" different-seal
stop_copy

# The controlled variant uses the fitted source with only the visibility-map
# call interposed. Its disposable copy and observations are separate from
# measurement. Neither fault injection nor the wait participates in fitting.
control="$root/reservation-site"
mkdir -m 700 "$control"
cp "$dir/"{Makefile,site_affinity.h,site_scope.h,site_measurement_seal.h,build_ids.h,windows.h,site-binding.h} "$control/"
cp "$dir/qi_measured_site.c" "$control/qi_measured_site_original.c"
cp "$QI_SRC/tests/phase7/select_carrier/site_seal_callback_control.c" "$control/qi_measured_site.c"
cp -R "$dir/include" "$control/"
make -C "$control" PG_CONFIG="$pg_config" all >"$control/build.log" 2>&1
sha256sum "$control/"{qi_measured_site.so,qi_measured_site.c,qi_measured_site_original.c,site_measurement_seal.h} >"$control/binaries.sha256"
active_copy="$root/reservation-control"
cp -a --reflink=auto "$DATA" "$active_copy"
PG_QI_SEAL_CONTROL_MODE=error start_copy "$active_copy" "$control/qi_measured_site" ready reservation-error
check reservation-error "$dir/seal-binding.json" reservation-error
stop_copy
PG_QI_SEAL_CONTROL_MODE=terminate start_copy "$active_copy" "$control/qi_measured_site" ready reservation-terminated
check reservation-terminated "$dir/seal-binding.json" reservation-terminated "$active_log"
stop_copy
PG_QI_SEAL_CONTROL_MODE=revoke start_copy "$active_copy" "$control/qi_measured_site" ready reservation-revoked
check reservation-revoked "$dir/seal-binding.json" reservation-revoked "$active_log"
stop_copy

sha256sum --strict -c "$root/original-heap.sha256" >"$root/original-heap-after.txt"
python3 - "$root" <<'PY'
import json, pathlib, sys
root = pathlib.Path(sys.argv[1])
records = {name: json.loads((root / (name + ".json")).read_text()) for name in (
    "data-change", "data-rejected", "stats-change", "stats-rejected", "different-seal",
    "reservation-error", "reservation-terminated", "reservation-revoked")}
(root / "seal-check-report.json").write_text(json.dumps({"status": "PASS", **records}, indent=2) + "\n")
print("Measured seal: fitted scans, reservation cleanup, revocation, data and statistics changes, and non-transferable windows verified")
PY
