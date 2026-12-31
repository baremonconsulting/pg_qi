#!/usr/bin/env bash
# Independent distribution experiment on private copies of a confirmed measurement.
# Usage: run.sh CONFIRMED_MEASUREMENT_DIR NEW_EXPERIMENT_DIR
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
original_data=${DATA:?prepared data directory}
[[ $original_data == "$base/bench/data" ]]
if "$pgbin/pg_ctl" -D "$original_data" status >/dev/null 2>&1; then
    printf 'The original measurement cluster must be stopped\n' >&2
    exit 1
fi
mkdir -m 700 -- "$output"
output=$(realpath "$output")
[[ "$output" != "$base"/* ]]
export PYTHONPATH="$base:$QI_SRC:$QI_SRC/tests/phase7/select_carrier"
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
assert profile.get("work_mem_kb", 4096) == 4096, "distribution experiment uses the original 4 MB profile"
if "postgres_configuration" in profile:
    assert json.loads((root / "profile-configuration.json").read_text()) == profile["postgres_configuration"]
assert read_binding(root)["binding_sha256"] == profile["data_seal_sha256"]
print(json.dumps(confirm(profile, json.loads(confirmation)), indent=2))
PY
seal=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["binding_sha256"])' "$base/seal-binding.json")
heap=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["relation_path"])' "$base/seal-binding.json")
sha256sum "$original_data/$heap" >"$output/original-heap.sha256"
sha256sum "$lab/"{fixtures.sql,fixtures.py,run.sh,sample.py} >"$output/experiment-inputs.sha256"
cp "$base/revisions.txt" "$output/base-revisions.txt"
mkdir -m 700 "$output/socket"
socket="$output/socket"
options="-c listen_addresses= -c max_connections=5 -c superuser_reserved_connections=0 -c max_parallel_workers_per_gather=0 -c duckdb.enable_external_access=off -c duckdb.autoinstall_known_extensions=off -c duckdb.autoload_known_extensions=off -c autovacuum=off -c duckdb.threads=1 -c duckdb.max_memory=768 -c duckdb.max_temp_directory_size=512MB -c duckdb.max_workers_per_postgres_scan=0"
active_data=
active_log=

stop_active() {
    if [[ -n "$active_data" ]]; then
        local data=$active_data log=$active_log
        local rc=0
        bash "$base/stop-sealed.sh" "$pgbin/pg_ctl" "$data" "$log" "$output/cleanup.log" || rc=$?
        if "$pgbin/pg_ctl" -D "$data" status >/dev/null 2>&1; then
            printf 'Measurement cluster still running at %s\n' "$data" >&2
            return 1
        fi
        active_data=
        return "$rc"
    fi
}
cleanup() {
    local rc=$?
    stop_active || rc=1
    exit "$rc"
}
trap cleanup EXIT

start_cluster() {
    local data=$1 label=$2 module=${3:-} expected=${4:-} preload=pg_duckdb,pg_qi
    [[ -z "$active_data" && "$data" == "$output/"* ]]
    if [[ -n "$module" ]]; then
        preload="pg_duckdb,$module,pg_qi"
    fi
    active_data=$data
    active_log="$output/$label-postmaster.log"
    (ulimit -v 3145728 && "$pgbin/pg_ctl" -D "$data" -l "$active_log" -w start \
        -o "-k $socket $options -c shared_preload_libraries=$preload")
    if [[ -n "$expected" ]]; then
        bash "$base/wait-seal.sh" "$active_log" "$expected" >"$output/$label-seal.txt"
    fi
}

psql() {
    PGOPTIONS='-c pg_qi.routing_mode=off -c duckdb.force_execution=off' \
        "$pgbin/psql" -XqAt -v ON_ERROR_STOP=1 -h "$socket" postgres "$@"
}

printf 'phase\tevent\tutc\texit\n' >"$output/phases.tsv"
run_phase() {
    local name=$1 log=$2 rc
    shift 2
    printf '%s\tstart\t%s\t\n' "$name" "$(date -u +%FT%TZ)" >>"$output/phases.tsv"
    if "$@" >"$log" 2>&1; then
        rc=0
    else
        rc=$?
    fi
    printf '%s\tend\t%s\t%s\n' "$name" "$(date -u +%FT%TZ)" "$rc" >>"$output/phases.tsv"
    return "$rc"
}

sample() {
    local data=$1 calibration=$2 out=$3 mode=$4 seal_id=$5
    shift 5
    python3 "$lab/sample.py" "$socket" "$data" "$calibration" "$out" "$mode" --seal "$seal_id" "$@"
}

# A second physical relation with the same rows is an identity-only control.
# The other three have independently verified low NDV, skew, and skew with NULLs.
paired="$output/paired-data"
cp -a --reflink=auto "$original_data" "$paired"
start_cluster "$paired" paired-setup
psql -f "$lab/fixtures.sql" >"$output/fixtures-load.log"
for distribution in equal low skew null; do
    python3 "$lab/fixtures.py" "$distribution" "$output/$distribution-proof.sql"
    psql -c 'SET search_path=pg_catalog' -c 'BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY' \
        -f "$output/$distribution-proof.sql" -c COMMIT >"$output/$distribution-proof.txt"
    [[ $(cat "$output/$distribution-proof.txt") == t ]]
done
psql -c CHECKPOINT
stop_active
# Creating the unrelated heaps must leave the canonical heap and guard unchanged.
[[ $(sha256sum "$paired/$heap" | cut -d' ' -f1) == $(cut -d' ' -f1 "$output/original-heap.sha256") ]]
start_cluster "$paired" paired "$base/qi_measured_site" ready
paired_rc=0
run_phase paired "$output/paired.log" sample "$paired" "$base/calibration.json" "$output/paired" paired "$seal" \
    reference equal low skew null || paired_rc=$?
stop_active
if [[ $paired_rc != 0 ]]; then
    printf 'paired=%s\nnegatives=NOT_RUN\nanchor=NOT_RUN\nvariants=NOT_RUN\n' "$paired_rc" >"$output/control-exits.txt"
    exit "$paired_rc"
fi

# Fresh diagnostic seals for the alternatives. Each clone gets the same canonical
# relation OID but a new physical file after a normal reload. Do not edit the
# reference loader, original proof, fitted windows or production site source.
printf 'distribution\tfit\tconfirmation\tgates\tpoints\tresource_sample\n' >"$output/variant-outcomes.tsv"
negative_rc=0
variant_rc=0
for distribution in low skew null; do
    variant="$output/v-$distribution"
    mkdir -m 700 "$variant" "$variant/socket"
    data="$variant/data"
    cp -a --reflink=auto "$paired" "$data"
    cp "$base/"{Makefile,qi_measured_site.c,site_affinity.h,site_scope.h,site_measurement_seal.h,seal_binding.py,seal-catalog.sql,seal-identity.sql,wait-seal.sh,check-server-log.sh,stop-sealed.sh,measurement_plan.py,margin_evidence.py,session_load.py,measure.py,fit.py,report.py,gates.py,cache-files.sql,fixture-windows.h,run.sh,check-gates.sh,point-reads.sh,point-reads.py,point-reads.json,fit-protocol.txt,build_ids.h,prepared-binaries.sha256,revisions.txt} "$variant/"
    if [[ -f "$base/profile-configuration.json" ]]; then
        cp "$base/profile-configuration.json" "$variant/"
    fi
    cp -a "$base/include" "$variant/"
    printf 'Experimental distribution %s; exact binaries of the original reference attempt.\n' "$distribution" >>"$variant/revisions.txt"
    printf 'PREFIX=%q\nDATA=%q\nQI_SRC=%q\nVARIANT_PROVIDER=%q\n' \
        "$PREFIX" "$data" "$QI_SRC" "$VARIANT_PROVIDER" >"$variant/env.sh"
    printf 'MONITOR_TRACK=\nMONITOR_PLANNING=\nMONITOR_SUFFIX=\nMONITOR_OPTIONS=\nMONITOR_BINARY=\n' >>"$variant/env.sh"
    python3 "$lab/fixtures.py" "$distribution" "$variant/comparison-heap-proof.sql" --reloaded
    start_cluster "$data" "$distribution-reload"
    psql -f "$base/seal-identity.sql" >"$variant/before-identity.txt"
    cat >"$variant/reload.sql" <<SQL
BEGIN;
TRUNCATE TABLE comparison_heap;
INSERT INTO comparison_heap SELECT * FROM comparison_$distribution ORDER BY id;
COMMIT;
VACUUM (FREEZE, ANALYZE) comparison_heap;
SQL
    psql -f "$variant/reload.sql" >"$variant/reload.log"
    psql -c 'SET search_path=pg_catalog' -c 'BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY' \
        -f "$variant/comparison-heap-proof.sql" -f "$variant/seal-catalog.sql" \
        -f "$variant/seal-identity.sql" -c COMMIT >"$variant/seal-probe.txt"
    psql -c CHECKPOINT
    stop_active
    python3 "$variant/seal_binding.py" "$variant" "$data"
    (cd "$variant" && sha256sum seal-binding.json site-binding.h seal-probe.txt \
        comparison-heap-proof.sql seal-catalog.sql seal-identity.sql >prepared-seal.sha256)
    new_seal=$(python3 - "$base/seal-binding.json" "$variant/seal-binding.json" <<'PY'
import json,sys
old,new = [json.load(open(path)) for path in sys.argv[1:]]
assert all(old[key] == new[key] for key in ('system_identifier','timeline','database','relation','logical_rows'))
assert old['filenumber'] != new['filenumber'] and old['heap_sha256'] != new['heap_sha256']
assert old['binding_sha256'] != new['binding_sha256'] and old['catalog_sha256'] != new['catalog_sha256']
print(new['binding_sha256'])
PY
)
    if [[ $distribution == low ]]; then
        # First use the exact original fitted module: a nominally matched
        # changed relation cannot make its old seal ready on restart.
        start_cluster "$data" drift "$base/qi_measured_site" unavailable
        run_phase drift "$output/drift.log" sample "$data" "$base/calibration.json" "$output/drift" drift unavailable low || negative_rc=1
        stop_active
        [[ $negative_rc == 0 ]] || exit 1
        # Now independently verify the new genuine seal, while retaining the
        # old fitted header byte for byte. It must still refuse old windows.
        cp "$base/windows.h" "$variant/old-fit-windows.h"
        cp "$variant/old-fit-windows.h" "$variant/windows.h"
        make -C "$variant" PG_CONFIG="$pg_config" -B all >"$variant/old-fit-build.log" 2>&1
        cp "$variant/qi_measured_site.so" "$variant/old-fit.so"
        sha256sum "$variant/old-fit.so" "$variant/old-fit-windows.h" "$variant/site-binding.h" >"$variant/old-fit.sha256"
        start_cluster "$data" old-fit-new-seal "$variant/old-fit" ready
        run_phase old-fit-new-seal "$output/old-fit-new-seal.log" sample "$data" "$base/calibration.json" \
            "$output/old-fit-new-seal" old-fit-new-seal "$new_seal" low || negative_rc=1
        stop_active
        [[ $negative_rc == 0 ]] || exit 1
    fi
    cp "$variant/fixture-windows.h" "$variant/windows.h"
    fit=NOT_RUN confirmation=NOT_RUN gates=NOT_RUN points=NOT_RUN resource=NOT_RUN
    if run_phase "$distribution-training" "$variant/training.log" env PGQI_MEASURE_VALUES=190001,580001,840001 \
            PGQI_MEASURE_SEED=16497913 PGQI_MEASURE_REPEATS=4 bash "$variant/run.sh" training &&
       run_phase "$distribution-validation" "$variant/validation.log" env PGQI_MEASURE_VALUES=190001,580001,840001 \
            PGQI_MEASURE_SEED=82401151 PGQI_MEASURE_REPEATS=6 bash "$variant/run.sh" validation; then
        cp "$variant/qi_measured_site.so" "$variant/collecting-site.so"
        sha256sum "$variant/collecting-site.so" "$variant/fixture-windows.h" >"$variant/collecting-site.sha256"
        if run_phase "$distribution-fit" "$variant/fit.log" python3 "$variant/fit.py" "$variant"; then
            fit=PASS
            cp "$variant/windows.h" "$variant/fitted-windows.h"
            if run_phase "$distribution-confirmation" "$variant/confirmation.log" bash "$variant/run.sh" confirmation &&
               run_phase "$distribution-report" "$variant/report.log" python3 "$variant/report.py" "$variant"; then
                confirmation=PASS
            else
                if [[ -f "$variant/confirmation-outcome.json" ]]; then
                    confirmation=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["status"])' "$variant/confirmation-outcome.json")
                else
                    confirmation=INCOMPLETE
                fi
            fi
            if [[ -f "$variant/confirmation-binaries.sha256" ]]; then
                sha256sum --strict -c "$variant/confirmation-binaries.sha256" >"$variant/fitted-binaries-verified.txt"
                cp "$variant/qi_measured_site.so" "$variant/fitted-site.so"
                sha256sum "$variant/fitted-site.so" "$variant/fitted-windows.h" >"$variant/fitted-site.sha256"
            fi
        else
            if [[ -f "$variant/fit-outcome.json" ]]; then
                fit=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["status"])' "$variant/fit-outcome.json")
            else
                fit=INVALID
            fi
        fi
    else
        fit=COLLECTION_FAIL
        if [[ -f "$variant/qi_measured_site.so" ]]; then
            cp "$variant/qi_measured_site.so" "$variant/collecting-site.so"
            sha256sum "$variant/collecting-site.so" "$variant/fixture-windows.h" >"$variant/collecting-site.sha256"
        fi
    fi
    if [[ $confirmation == PASS ]]; then
        if run_phase "$distribution-gates" "$variant/gates.log" bash "$variant/check-gates.sh"; then gates=PASS; else gates=FAIL; fi
        if run_phase "$distribution-points" "$variant/point-reads.log" bash "$variant/point-reads.sh"; then points=PASS; else points=FAIL; fi
        mode=fitted
        calibration="$variant/calibration.json"
    else
        # A collecting module is useful for diagnostic resource measurements,
        # including a budget refusal. Never treat its synthetic window as fit.
        cp "$variant/fixture-windows.h" "$variant/windows.h"
        make -C "$variant" PG_CONFIG="$pg_config" -B all >"$variant/diagnostic-build.log" 2>&1
        mode=collecting
        calibration="$base/calibration.json"
    fi
    sha256sum "$variant/qi_measured_site.so" "$variant/windows.h" "$variant/site-binding.h" >"$variant/resource-sample.sha256"
    start_cluster "$data" "$distribution-resource" "$variant/qi_measured_site" ready
    if run_phase "$distribution-resource" "$variant/resource.log" sample "$data" "$calibration" "$variant/resource" \
            "$mode" "$new_seal" "$distribution"; then
        resource=PASS
    elif [[ -f "$variant/resource/report.json" ]]; then
        resource=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["status"])' "$variant/resource/report.json")
    else
        resource=INCOMPLETE
    fi
    stop_active
    # A complete performance failure is a valid result of this experiment.
    # Missing/invalid samples and failed gates must remain visible as failures.
    case "$fit/$confirmation" in
        PASS/PASS) [[ $gates == PASS && $points == PASS && $resource == PASS ]] || variant_rc=1 ;;
        PERFORMANCE_FAIL/NOT_RUN|PASS/PERFORMANCE_FAIL)
            [[ $resource == PASS || $resource == COLLECTION_REFUSAL ]] || variant_rc=1 ;;
        *) variant_rc=1 ;;
    esac
    printf '%s\t%s\t%s\t%s\t%s\t%s\n' "$distribution" "$fit" "$confirmation" "$gates" "$points" "$resource" >>"$output/variant-outcomes.tsv"
    [[ $resource != FAIL && $resource != INCOMPLETE ]] || exit 1
done

# Revisit the original data under the unchanged fitted site at the end of the
# time-ordered experiment, with the same held-out sample schedule.
start_cluster "$paired" anchor "$base/qi_measured_site" ready
anchor_rc=0
run_phase anchor "$output/anchor.log" sample "$paired" "$base/calibration.json" "$output/anchor" paired "$seal" reference || anchor_rc=$?
stop_active
sha256sum --strict -c "$output/original-heap.sha256" >"$output/original-heap-after.txt"
[[ $(sha256sum "$paired/$heap" | cut -d' ' -f1) == $(cut -d' ' -f1 "$output/original-heap.sha256") ]]
printf 'paired=%s\nnegatives=%s\nanchor=%s\nvariants=%s\n' "$paired_rc" "$negative_rc" "$anchor_rc" "$variant_rc" >"$output/control-exits.txt"
[[ $paired_rc == 0 && $negative_rc == 0 && $anchor_rc == 0 && $variant_rc == 0 ]]
