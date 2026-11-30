#!/usr/bin/env bash

record_select_source() {
    local label=$1 root=$2 manifest=$3 revision tree
    shift 3
    (
        cd "$root"
        rg --files --no-ignore -g 'Makefile' -g 'Makefile.global' -g '*.c' -g '*.h' -g '*.cpp' -g '*.hpp' \
            -g '*.py' -g '*.sh' -g '*.control' -g '*.sql' -g '*.env' -0 "$@" \
            | LC_ALL=C sort -z | xargs -0 sha256sum
    ) >"$manifest"
    tree=$(git -C "$root" rev-parse --show-toplevel 2>/dev/null || true)
    revision=manifest-only
    if [[ "$tree" == "$(realpath "$root")" ]]; then
        revision=$(git -C "$root" rev-parse HEAD)
        if [[ -n "$(git -C "$root" status --porcelain)" ]]; then
            revision+=+working-tree
        fi
    fi
    printf '%s_source=%s\n' "$label" "$revision"
    sha256sum "$manifest"
}

finish_select_suite() {
    local status=$1 bindir=$2 output=$3
    if "$bindir/pg_ctl" -D "$output/data" status >/dev/null 2>&1; then
        "$bindir/pg_ctl" -D "$output/data" -m fast -w stop >>"$output/cleanup.log" || status=1
    fi
    printf 'suite_exit=%s\n' "$status"
    exit "$status"
}
