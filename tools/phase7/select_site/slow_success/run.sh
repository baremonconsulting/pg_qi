#!/usr/bin/env bash
# Use a separately confirmed, stopped unmonitored measurement. Retain the
# production binaries and fitted site; add only a test executor-delay hook.
set -euo pipefail
umask 077
export PYTHONDONTWRITEBYTECODE=1
lab=$(cd "$(dirname "$0")" && pwd)
base=$(realpath "${1:?confirmed measurement directory}")
output=${2:?new experiment directory}
# shellcheck source=/dev/null
source "$base/env.sh"
[[ -z ${MONITOR_TRACK:-} && -z ${MONITOR_BINARY:-} ]]
pg_config="$PREFIX/bin/pg_config"
pgbin=$("$pg_config" --bindir)
[[ $DATA == "$base/bench/data" ]]
if "$pgbin/pg_ctl" -D "$DATA" status >/dev/null 2>&1; then
    printf 'The original measurement cluster must be stopped\n' >&2
    exit 1
fi
mkdir -m 700 -- "$output"
output=$(realpath "$output")
[[ "$output" != "$base"/* ]]
export PYTHONPATH="$base:$QI_SRC:$QI_SRC/tests/phase7/select_carrier:$QI_SRC/tools/phase7/select_site/distributions"
source_root=$(git -C "$lab" rev-parse --show-toplevel)
revision=$(git -C "$source_root" rev-parse HEAD)
tree=$(git -C "$source_root" rev-parse 'HEAD^{tree}')
[[ $(realpath "$QI_SRC") == "$source_root" ]]
test -z "$(git -C "$source_root" status --porcelain --untracked-files=normal)"
build=$(dirname "$PREFIX")
test "$(cat "$build/build.exit")" = 0
grep -Fx "pg_qi_revision=$revision" "$build/manifest.txt" >"$output/source-identity.txt"
grep -E "^pg_qi $revision " "$base/revisions.txt" >>"$output/source-identity.txt"
printf 'tree=%s\n' "$tree" >>"$output/source-identity.txt"
(cd "$source_root" && sha256sum --strict -c "$build/sources.sha256") >"$output/source-manifest-verified.txt"
(cd "$build" && sha256sum --strict -c install.sha256) >"$output/install-verified.txt"
cp "$build/manifest.txt" "$output/build-manifest.txt"
(cd "$base" && sha256sum --strict -c prepared-seal.sha256) >"$output/base-seal-verified.txt"
sha256sum --strict -c "$base/prepared-binaries.sha256" "$base/confirmation-binaries.sha256" >"$output/base-binaries-verified.txt"
python3 - "$base" <<'PY' >"$output/base-confirmation-verified.json"
import hashlib, json, sys
from pathlib import Path
from report import confirm
from seal_binding import read_binding
root = Path(sys.argv[1])
calibration = (root / "calibration.json").read_bytes()
confirmation = (root / "confirmation-samples.json").read_bytes()
outcome = json.loads((root / "confirmation-outcome.json").read_text())
assert outcome["status"] == "PASS"
assert outcome["calibration_sha256"] == hashlib.sha256(calibration).hexdigest()
assert outcome["confirmation_sha256"] == hashlib.sha256(confirmation).hexdigest()
profile = json.loads(calibration)
assert read_binding(root)["binding_sha256"] == profile["data_seal_sha256"]
print(json.dumps(confirm(profile, json.loads(confirmation)), indent=2))
PY
heap=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["relation_path"])' "$base/seal-binding.json")
sha256sum "$DATA/$heap" >"$output/original-heap.sha256"
sha256sum "$lab/"{run.sh,qi_slow_test.c,feedback.py} >"$output/experiment-inputs.sha256"
cp "$base/"{revisions.txt,calibration.json,confirmation-outcome.json,seal-binding.json} "$output/"
mkdir -m 700 "$output/hook" "$output/socket"
cp "$lab/qi_slow_test.c" "$output/hook/"
cat >"$output/hook/Makefile" <<'MAKE'
MODULES = qi_slow_test
PG_CFLAGS += -Werror
PGXS := $(shell $(PG_CONFIG) --pgxs)
include $(PGXS)
MAKE
make -C "$output/hook" PG_CONFIG="$pg_config" all >"$output/hook-build.log" 2>&1
sha256sum "$output/hook/qi_slow_test.so" "$base/qi_measured_site.so" >"$output/experiment-binaries.sha256"
cp -a --reflink=auto "$DATA" "$output/data"
test "$(sha256sum "$output/data/$heap" | cut -d' ' -f1)" = "$(cut -d' ' -f1 "$output/original-heap.sha256")"
log="$output/postmaster.log"
active=false
finish() {
    local status=$?
    if [[ $active == true ]]; then
        bash "$base/stop-sealed.sh" "$pgbin/pg_ctl" "$output/data" "$log" "$output/cleanup.log" || status=1
    fi
    sha256sum --strict -c "$output/original-heap.sha256" >"$output/original-heap-verified.txt" || status=1
    test "$(sha256sum "$output/data/$heap" | cut -d' ' -f1)" = "$(cut -d' ' -f1 "$output/original-heap.sha256")" || status=1
    printf '%s\n' "$status" >"$output/experiment.exit"
    exit "$status"
}
trap finish EXIT
active=true
(ulimit -v 3145728 && "$pgbin/pg_ctl" -D "$output/data" -l "$log" -w start \
    -o "-k $output/socket -c listen_addresses= -c max_connections=5 -c superuser_reserved_connections=0 -c max_parallel_workers_per_gather=0 -c shared_preload_libraries=pg_duckdb,$base/qi_measured_site,$output/hook/qi_slow_test,pg_qi -c duckdb.enable_external_access=off -c duckdb.autoinstall_known_extensions=off -c duckdb.autoload_known_extensions=off -c autovacuum=off -c duckdb.threads=1 -c duckdb.max_memory=768 -c duckdb.max_temp_directory_size=512MB -c duckdb.max_workers_per_postgres_scan=0")
bash "$base/wait-seal.sh" "$log" ready >"$output/seal-ready.txt"
python3 "$lab/feedback.py" "$output" | tee "$output/feedback.log"
