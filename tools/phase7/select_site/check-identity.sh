#!/usr/bin/env bash
# Functional control of the grouped calibration's runtime identity and expiry.
# An explicit fixture run uses collecting windows and does not qualify performance.
set -euo pipefail
dir=$(cd "$(dirname "$0")" && pwd)
source "$dir/env.sh"
test "${FAMILY:-triple}" = grouped
mode=${1:?choose fixture or fitted}
case "$mode" in
    fixture|fitted) ;;
    *) exit 2 ;;
esac
output="$dir/identity-$mode"
mkdir -m 700 "$output"
sha256sum -c "$dir/prepared-binaries.sha256" >"$output/inputs.txt"
(cd "$dir" && sha256sum -c prepared-workload.sha256) >>"$output/inputs.txt"
(cd "$dir" && sha256sum --strict -c prepared-seal.sha256) >>"$output/inputs.txt"
pg_config="$PREFIX/bin/pg_config"
pgbin=$("$pg_config" --bindir)
pglib=$("$pg_config" --pkglibdir)
if "$pgbin/pg_ctl" -D "$DATA" status >/dev/null 2>&1; then exit 1; fi
data_copy="$output/data"
cp -a --reflink=auto "$DATA" "$data_copy"
if [[ "$mode" == fitted ]]; then
    test -s "$dir/confirmation-report.json"
    sha256sum -c "$dir/confirmation-binaries.sha256" >>"$output/inputs.txt"
    sha256sum -c "$dir/confirmation-calibration.sha256" >>"$output/inputs.txt"
    mask=$(python3 -c 'import json,sys; print(",".join(map(str,json.load(open(sys.argv[1]))["cpu_affinity"])))' "$dir/calibration.json")
else
    mask=$(python3 -c 'import os; print(",".join(map(str,sorted(os.sched_getaffinity(0)))))')
fi
for variant in valid expired; do
    if [[ "$mode" == fitted && "$variant" == valid ]]; then continue; fi
    target="$output/$variant"
    mkdir -m 700 "$target"
    cp "$dir/"{Makefile,qi_measured_site.c,site_affinity.h,site_scope.h,site_measurement_seal.h,site-binding.h,build_ids.h} "$target/"
    cp -r "$dir/include" "$target/"
    if [[ "$mode" == fitted ]]; then
        cp "$dir/windows.h" "$target/windows.h"
    else
        cp "$dir/fixture-windows.h" "$target/windows.h"
        printf '\n#define SITE_CPU_AFFINITY {%s}\n' "$mask" >>"$target/windows.h"
    fi
    if [[ "$variant" == expired ]]; then
        sed -i -e 's/^#define SITE_VALID_FROM .*/#define SITE_VALID_FROM INT64CONST(0)/' \
               -e 's/^#define SITE_EXPIRES_AT .*/#define SITE_EXPIRES_AT INT64CONST(1)/' "$target/build_ids.h"
        diff -u "$dir/build_ids.h" "$target/build_ids.h" >"$target/expiry.diff" || true
    fi
    make -C "$target" PG_CONFIG="$pg_config" all >"$target/build.log" 2>&1
    sha256sum "$target/qi_measured_site.so" "$target/build_ids.h" "$target/windows.h" "$target/site-binding.h" >"$target/build.sha256"
done
for phase in valid-before expired valid-after; do
    variant=valid
    if [[ "$phase" == expired ]]; then variant=expired; fi
    module="$output/$variant/qi_measured_site.so"
    if [[ "$variant" == valid && "$mode" == fitted ]]; then
        module="$dir/qi_measured_site.so"
        sha256sum -c "$dir/confirmation-binaries.sha256" >>"$output/inputs.txt"
    fi
    sha256sum "$module" >"$output/$phase-module.sha256"
    log="$output/$phase-postmaster.log"
    (ulimit -v 3145728 && "$pgbin/pg_ctl" -D "$data_copy" -l "$log" -w start -o "-k $dir/socket -c listen_addresses= -c max_connections=5 -c superuser_reserved_connections=0 -c max_parallel_workers_per_gather=0 -c shared_preload_libraries=pg_duckdb,$module,pg_qi${MONITOR_SUFFIX:-} ${MONITOR_OPTIONS:-} -c duckdb.enable_external_access=off -c duckdb.autoinstall_known_extensions=off -c duckdb.autoload_known_extensions=off -c autovacuum=off -c duckdb.threads=1 -c duckdb.max_memory=768 -c duckdb.max_temp_directory_size=512MB -c duckdb.max_workers_per_postgres_scan=0")
    trap 'status=$?; bash "$dir/stop-sealed.sh" "$pgbin/pg_ctl" "$data_copy" "$log" "$output/cleanup.log" || status=1; exit "$status"' EXIT
    expected=ready
    if [[ "$phase" == expired ]]; then expected=unavailable; fi
    bash "$dir/wait-seal.sh" "$log" "$expected" >"$output/$phase-seal-ready.txt"
    paths=$("$pgbin/psql" -XqAt -v ON_ERROR_STOP=1 -h "$dir/socket" -f "$dir/cache-files.sql" postgres)
    while IFS= read -r path; do cat "$data_copy/$path" >/dev/null; done <<<"$paths"
    PYTHONPATH="$QI_SRC/tests/phase7/select_carrier" python3 "$dir/check-identity.py" "$dir/socket" "$phase" "$mask" "$output/$phase.json"
    trap - EXIT
    bash "$dir/stop-sealed.sh" "$pgbin/pg_ctl" "$data_copy" "$log" "$output/cleanup.log"
done
python3 - "$output" "$mode" <<'PY'
import json,sys
from pathlib import Path
root = Path(sys.argv[1])
rows = [json.loads((root / (phase + '.json')).read_text()) for phase in ('valid-before','expired','valid-after')]
assert all(row['result'] == rows[0]['result'] and row['descriptor'] == rows[0]['descriptor'] for row in rows)
(root / 'identity-report.json').write_text(json.dumps({'status': 'PASS', 'phase': sys.argv[2], 'controls': rows}, indent=2) + '\n')
print(f'PASS {sys.argv[2]}: exact affinity, changed affinity refusal, restored affinity, expired calibration, restored calibration')
PY
