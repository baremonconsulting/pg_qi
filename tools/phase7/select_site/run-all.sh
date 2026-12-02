#!/usr/bin/env bash
set -euo pipefail
b=$(cd "$(dirname "$0")" && pwd)
mkdir -m 700 "$b/.run-all"
set -o noclobber
for phase in training validation confirmation replacement gates points; do
    test ! -e "$b/.phase-$phase"
done
cp "$b/fixture-windows.h" "$b/windows.h"
env PGQI_MEASURE_SEED=16497913 PGQI_MEASURE_REPEATS=4 bash "$b/run.sh" training >"$b/training.log" 2>&1
env PGQI_MEASURE_SEED=82401151 PGQI_MEASURE_REPEATS=6 bash "$b/run.sh" validation >"$b/validation.log" 2>&1
python3 "$b/fit.py" "$b" >"$b/fit.log" 2>&1
env PGQI_MEASURE_SEED=97581397 PGQI_MEASURE_REPEATS=6 PGQI_MEASURE_VALUES=385001,710001 \
    bash "$b/run.sh" confirmation >"$b/confirmation.log" 2>&1
python3 "$b/report.py" "$b" >"$b/report.log" 2>&1
bash "$b/check-replacement.sh" >"$b/replacement.log" 2>&1
bash "$b/check-gates.sh" >"$b/gates.log" 2>&1
bash "$b/point-reads.sh" >"$b/point-reads.log" 2>&1
cat "$b/report.log" "$b/replacement.log" "$b/gates.log" "$b/point-reads.log"
