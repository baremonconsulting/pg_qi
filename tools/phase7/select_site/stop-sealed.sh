#!/usr/bin/env bash
set -euo pipefail
pgctl=${1:?pg_ctl required}
data=${2:?private data directory required}
log=${3:?postmaster log required}
cleanup=${4:?cleanup log required}
"$pgctl" -D "$data" -m fast -w stop >>"$cleanup"
bash "$(dirname "$0")/check-server-log.sh" "$log"
