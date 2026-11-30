#!/usr/bin/env bash

set -euo pipefail

repo=$(cd "$(dirname "$0")/../.." && pwd)
work=$(mktemp -d)
trap 'status=$?; rm -rf "$work"; printf "suite_exit=%s\n" "$status"; exit "$status"' EXIT

${CC:-cc} -std=c11 -Wall -Wextra -Werror -O1 -g \
    -fsanitize=address,undefined -fno-omit-frame-pointer \
    -I"$repo/src/include" \
    "$repo/src/qi_benefit_model.c" \
    "$repo/tests/phase7/benefit_model_contract.c" \
    -o "$work/benefit-model-contract" -lm
printf 'pg_qi_source=%s\n' "$(git -C "$repo" rev-parse HEAD 2>/dev/null || printf manifest-only)"
sha256sum "$repo/src/qi_benefit_model.c" "$repo/src/include/pg_qi/qi_benefit_model.h" \
    "$repo/tests/phase7/benefit_model_contract.c" "$work/benefit-model-contract"
ASAN_OPTIONS=halt_on_error=1:abort_on_error=1 \
UBSAN_OPTIONS=halt_on_error=1:abort_on_error=1 \
    "$work/benefit-model-contract"
