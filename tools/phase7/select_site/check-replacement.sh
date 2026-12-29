#!/usr/bin/env bash
set -euo pipefail
dir=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=/dev/null
source "$dir/env.sh"
mkdir -m 700 "$dir/.phase-replacement"
sha256sum -c "$dir/prepared-binaries.sha256" >"$dir/replacement-inputs.txt"
(cd "$dir" && sha256sum --strict -c prepared-seal.sha256) >>"$dir/replacement-inputs.txt"
(cd "$dir" && sha256sum --strict -c prepared-workload.sha256) >>"$dir/replacement-inputs.txt"
sha256sum -c "$dir/confirmation-binaries.sha256" "$dir/confirmation-calibration.sha256" >>"$dir/replacement-inputs.txt"
expected=$PREFIX
replacement=$(mktemp -d "$dir/replacement.XXXXXXXX")
expected_bin=$(realpath "$("$expected/bin/pg_config" --bindir)")
expected_lib=$(realpath "$("$expected/bin/pg_config" --pkglibdir)")
sha256sum "$expected_bin/postgres" "$expected_lib/"{pg_qi.so,pg_duckdb.so,libduckdb.so} ${MONITOR_BINARY:+"$MONITOR_BINARY"} \
    >"$dir/replacement-original.sha256"
cp -a --reflink=auto "$expected/." "$replacement"
replacement_bin=$(realpath "$("$replacement/bin/pg_config" --bindir)")
replacement_lib=$(realpath "$("$replacement/bin/pg_config" --pkglibdir)")
if ! [[ "$replacement_bin" == "$replacement/"* && "$replacement_lib" == "$replacement/"* ]]; then
    printf 'Replacement pg_config must resolve its bin and library paths within %s\n' "$replacement" >&2
    exit 1
fi
install -m755 "$VARIANT_PROVIDER" "$replacement_lib/pg_duckdb.so"
cmp "$expected_bin/postgres" "$replacement_bin/postgres"
for file in pg_qi.so libduckdb.so ${MONITOR_BINARY:+pg_stat_statements.so}; do
    cmp "$expected_lib/$file" "$replacement_lib/$file"
done
if cmp -s "$expected_lib/pg_duckdb.so" "$replacement_lib/pg_duckdb.so"; then
    exit 1
fi
sha256sum "$expected_lib/pg_duckdb.so" "$replacement_lib/pg_duckdb.so" >"$dir/replacement-providers.sha256"

cat >"$dir/replacement-input.sql" <<'SQL'
SET default_transaction_read_only=on;
SET work_mem='4MB';
SET jit=off;
SET enable_presorted_aggregate=off;
SET max_parallel_workers_per_gather=0;
SET plan_cache_mode=force_custom_plan;
SET duckdb.force_execution=off;
SET pg_qi.routing_mode=qualified;
SQL
if [[ "${FAMILY:-triple}" == grouped ]]; then
    PYTHONPATH="$dir" python3 - >>"$dir/replacement-input.sql" <<'PY'
from grouped_subject import grouped_select
from measurement_plan import GROUPED_CONTROL_VALUE
print(grouped_select(f"BIGINT '{GROUPED_CONTROL_VALUE}'") + ";")
PY
else
    printf '%s\n' 'SELECT count(DISTINCT aa), count(DISTINCT ab), count(DISTINCT ac), count(DISTINCT ad), count(DISTINCT ae), count(DISTINCT af), count(DISTINCT ag), 0.99999999999999999999999999999999999999::numeric AS amount FROM comparison_heap WHERE id >= 580001;' >>"$dir/replacement-input.sql"
fi
printf '%s\n' 'SHOW pg_qi.qualified_evidence;' >>"$dir/replacement-input.sql"

for phase in control-before replaced control-after; do
    pgbin=$expected_bin
    if [[ "$phase" == replaced ]]; then pgbin=$replacement_bin; fi
    pgctl="$pgbin/pg_ctl"
    if "$pgctl" -D "$DATA" status >/dev/null 2>&1; then exit 1; fi
    (ulimit -v 3145728 && "$pgctl" -D "$DATA" -l "$dir/$phase-postmaster.log" -w start -o "-k $dir/socket -c listen_addresses= -c max_connections=2 -c superuser_reserved_connections=0 -c max_parallel_workers_per_gather=0 -c shared_preload_libraries=pg_duckdb,$dir/qi_measured_site,pg_qi${MONITOR_SUFFIX:-} ${MONITOR_OPTIONS:-} -c duckdb.enable_external_access=off -c duckdb.autoinstall_known_extensions=off -c duckdb.autoload_known_extensions=off -c autovacuum=off -c duckdb.threads=1 -c duckdb.max_memory=768 -c duckdb.max_workers_per_postgres_scan=0 -c duckdb.max_temp_directory_size=512MB")
    trap 'status=$?; bash "$dir/stop-sealed.sh" "$pgctl" "$DATA" "$dir/$phase-postmaster.log" "$dir/replacement-cleanup.log" || status=1; exit "$status"' EXIT
    bash "$dir/wait-seal.sh" "$dir/$phase-postmaster.log" ready >"$dir/$phase-seal-ready.txt"
    paths=$("$pgbin/psql" -XqAt -v ON_ERROR_STOP=1 -h "$dir/socket" -f "$dir/cache-files.sql" postgres)
    while IFS= read -r path; do cat "$DATA/$path" >/dev/null; done <<<"$paths"
    "$pgbin/psql" -XqAt -v ON_ERROR_STOP=1 -h "$dir/socket" postgres < "$dir/replacement-input.sql" >"$dir/$phase-result.txt"
    trap - EXIT
    bash "$dir/stop-sealed.sh" "$pgctl" "$DATA" "$dir/$phase-postmaster.log" "$dir/replacement-cleanup.log"
done
sha256sum -c "$dir/replacement-original.sha256" >"$dir/replacement-original-verify.txt"

python3 - "$dir" <<'PY'
import json
import sys
from pathlib import Path

root = Path(sys.argv[1])
reference = None
results = {}
for case, engine, reason, scans in (
    ("control-before", "duckdb", "selected", "1"),
    ("replaced", "postgresql", "calibration", "0"),
    ("control-after", "duckdb", "selected", "1"),
):
    *values, audit = (root / f"{case}-result.txt").read_text().splitlines()
    reference = reference or values
    assert reference == values, (case, values)
    row = dict(field.split("=", 1) for field in audit.split(";"))
    assert (row["engine"], row["reason"], row["provider_scans"]) == (engine, reason, scans), (case, row)
    results[case] = row
(root / "replacement-report.json").write_text(json.dumps(results, indent=2) + "\n")
print("Both controls selected DuckDB. Replacing only its provider invalidated the calibration.")
PY
