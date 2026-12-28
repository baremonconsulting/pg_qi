#!/usr/bin/env bash
# pg_ctl can return success when a child crashed during server shutdown.
set -euo pipefail
log=${1:?postmaster log required}
if grep -Eq 'TRAP:|PANIC:|abnormal database system shutdown|background worker "pg_qi measured seal".*(terminated by signal|exited with exit code [1-9])' "$log"; then
    printf 'Abnormal measured PostgreSQL process exit in %s\n' "$log" >&2
    exit 1
fi
grep -Fq 'database system is shut down' "$log"
