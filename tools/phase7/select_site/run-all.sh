#!/usr/bin/env bash
set -euo pipefail
b=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=/dev/null
source "$b/env.sh"
mkdir -m 700 "$b/.run-all"
set -o noclobber
for phase in lifecycle training validation confirmation instances replacement gates points identity pgss seal; do
    test ! -e "$b/.phase-$phase"
done
# Keep the first terminal status of every phase. A started phase without an
# end record is incomplete. No phase may be rerun in this attempt.
events="$b/qualification-phases.tsv"
printf 'phase\tevent\tutc\texit\n' >"$events"
run_phase() {
    local phase=$1 log=$2 rc
    shift 2
    printf '%s\tstart\t%s\t\n' "$phase" "$(date -u +%FT%TZ)" >>"$events"
    if "$@" >"$b/$log" 2>&1; then
        rc=0
    else
        rc=$?
    fi
    printf '%s\tend\t%s\t%s\n' "$phase" "$(date -u +%FT%TZ)" "$rc" >>"$events"
    return "$rc"
}
cp "$b/fixture-windows.h" "$b/windows.h"
run_phase lifecycle lifecycle.log bash "$b/check-lifecycle.sh"
run_phase training training.log env -u PGQI_MEASURE_VALUES \
    PGQI_MEASURE_SEED=16497913 PGQI_MEASURE_REPEATS=4 bash "$b/run.sh" training
run_phase validation validation.log env -u PGQI_MEASURE_VALUES \
    PGQI_MEASURE_SEED=82401151 PGQI_MEASURE_REPEATS=6 bash "$b/run.sh" validation
run_phase fit fit.log python3 "$b/fit.py" "$b"
run_phase confirmation confirmation.log bash "$b/run.sh" confirmation
run_phase report report.log python3 "$b/report.py" "$b"
run_phase instances instances.log bash "$b/check-instances.sh"
run_phase replacement replacement.log bash "$b/check-replacement.sh"
run_phase gates gates.log bash "$b/check-gates.sh"
run_phase points point-reads.log bash "$b/point-reads.sh"
cat "$b/lifecycle.log" "$b/report.log" "$b/instances.log" "$b/replacement.log" "$b/gates.log" "$b/point-reads.log"
if [[ "${FAMILY:-triple}" == grouped ]]; then
    run_phase identity identity.log bash "$b/check-identity.sh" fitted
    cat "$b/identity.log"
fi
if [[ -n ${MONITOR_TRACK:-} ]]; then
    run_phase pgss pgss.log bash "$b/check-pgss.sh"
    cat "$b/pgss.log"
fi
run_phase seal seal-check.log bash "$b/check-seal.sh"
cat "$b/seal-check.log"
