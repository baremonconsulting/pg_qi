#!/usr/bin/env bash
set -euo pipefail

repo=$(cd "$(dirname "$0")/../.." && pwd)
config=${PG_CONFIG:?pg_config of the tested PostgreSQL build is required}
server=$("$config" --includedir-server)
work=$(mktemp -d)
cleanup() {
    local status=$?
    trap - EXIT
    rm -rf "$work"
    printf 'suite_exit=%s\n' "$status"
    exit "$status"
}
trap cleanup EXIT

# Link the production translation units, replacing external clock reads in this
# standalone executable. The clock of the server and host is never changed.
${CC:-cc} -std=gnu11 -D_GNU_SOURCE -Wall -Wextra -Werror -Wno-unused-parameter -Wno-sign-compare \
    -O1 -g -fsanitize=address,undefined -fno-omit-frame-pointer -fno-pie -no-pie \
    -ffunction-sections -fdata-sections -Wl,--gc-sections -Wl,--wrap=clock_gettime \
    -I"$server" -I"$repo/src/include" \
    "$repo/src/qi_stage_timing.c" "$repo/src/qi_select_route_budget.c" \
    "$repo/src/qi_select_route_feedback.c" "$repo/src/qi_select_route_site.c" \
    "$repo/tests/phase7/feedback_clock_contract.c" -o "$work/feedback-clock-contract"
printf 'postgres_version=%s\n' "$("$config" --version)"
sha256sum "$repo/src/qi_stage_timing.c" "$repo/src/qi_select_route_budget.c" \
    "$repo/src/qi_select_route_feedback.c" "$repo/src/qi_select_route_site.c" \
    "$repo/tests/phase7/feedback_clock_contract.c" "$repo/tests/phase7/verify_feedback_clock.sh" \
    "$work/feedback-clock-contract"
ASAN_OPTIONS=halt_on_error=1:abort_on_error=1 \
UBSAN_OPTIONS=halt_on_error=1:abort_on_error=1 "$work/feedback-clock-contract"
