#!/usr/bin/env bash

set -euo pipefail

repo=$(cd "$(dirname "$0")/../.." && pwd)
work=$(mktemp -d)
trap 'status=$?; rm -rf "$work"; printf "suite_exit=%s\n" "$status"; exit "$status"' EXIT

${CC:-cc} -std=c11 -D_GNU_SOURCE -Wall -Wextra -Werror -O1 -g \
    -fsanitize=address,undefined -fno-omit-frame-pointer \
    -I"$repo/tools/phase7/select_site" \
    "$repo/tests/phase7/site_scope_contract.c" \
    -o "$work/site-scope-contract"
sha256sum "$repo/tools/phase7/select_site/site_scope.h" "$repo/tools/phase7/select_site/site_affinity.h" \
    "$repo/tests/phase7/site_scope_contract.c" \
    "$work/site-scope-contract"
ASAN_OPTIONS=halt_on_error=1:abort_on_error=1 \
UBSAN_OPTIONS=halt_on_error=1:abort_on_error=1 \
    "$work/site-scope-contract"
