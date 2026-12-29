#!/usr/bin/env bash
# Wait without opening a regular backend before the seal guard is established.
set -euo pipefail
log=${1:?postmaster log required}
expected=${2:?ready or unavailable required}
case "$expected" in ready|unavailable) ;; *) exit 2 ;; esac
for ((attempt=0; attempt<600; attempt++)); do
    if [[ -f $log ]]; then
        if grep -Fq 'pg_qi measured seal unavailable:' "$log"; then
            grep -Fm1 'pg_qi measured seal unavailable:' "$log"
            [[ $expected == unavailable ]]
            exit
        fi
        if grep -Fq 'pg_qi measured seal ready:' "$log"; then
            grep -Fm1 'pg_qi measured seal ready:' "$log"
            [[ $expected == ready ]]
            exit
        fi
    fi
    sleep .1
done
printf 'Timed out waiting for the measured-site seal in %s\n' "$log" >&2
exit 1
