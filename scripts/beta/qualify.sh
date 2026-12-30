#!/usr/bin/env bash
set -euo pipefail
umask 077

build=$(realpath "${1:?completed beta build directory is required}")
output=${2:?path to a new qualification directory is required}
revision=${3:?expected pg_qi source commit is required}
root=$(cd "$(dirname "$0")/../.." && pwd)
[[ $revision =~ ^[0-9a-f]{40}$ ]]

mkdir -- "$output"
output=$(realpath "$output")
trap 'printf "%s\n" "$?" >"$output/qualification.exit"' EXIT
for stage in functional measurement sanitizer stats-confidence; do
    printf 'NOT_RUN\n' >"$output/$stage.status"
done

export PG_CONFIG="$build/prefix/bin/pg_config"
export PG_DUCKDB_SOURCE="$build/upstream/pg_duckdb-18"
export PG_QI_BUILD_ID=$revision
source "$root/deps/pg_duckdb.env"
unset PG18_SHA
source "$root/.github/scripts/ci-postgresql-pin.sh" 18

{
    test "$(cat "$build/build.exit")" = 0
    grep -Fx "pg_qi_revision=$revision" "$build/manifest.txt"
    grep -Fx "postgres_source=$source_sha" "$build/manifest.txt"
    grep -Fx "pg_duckdb_patch_tree=$PG_DUCKDB_QUALIFIED_TREE" "$build/manifest.txt"
    test "$(git -C "$PG_DUCKDB_SOURCE" rev-parse 'HEAD^{tree}')" = "$PG_DUCKDB_QUALIFIED_TREE"
    test "$(git -C "$PG_DUCKDB_SOURCE/third_party/duckdb" rev-parse HEAD)" = "$DUCKDB_SHA"
    (cd "$build" && sha256sum -c install.sha256)
    (cd "$root" && sha256sum -c "$build/sources.sha256")
} >"$output/inputs.log" 2>&1

sanitizer=$(sed -n 's/^sanitizer=//p' "$build/manifest.txt")
case "$sanitizer" in
    none) ;;
    address)
        export QI_SELECT_ADDRESS_BASELINE=postmaster
        export ASAN_OPTIONS="${ASAN_OPTIONS:-detect_leaks=0:detect_stack_use_after_return=0}:abort_on_error=1:log_path=$output/sanitizer-logs/asan"
        ;;
    undefined)
        export UBSAN_OPTIONS="${UBSAN_OPTIONS:-print_stacktrace=1}:abort_on_error=1:halt_on_error=1:log_path=$output/sanitizer-logs/ubsan"
        ;;
    *) printf 'Unsupported sanitizer %s\n' "$sanitizer" >&2; exit 2 ;;
esac
if [ "$sanitizer" != none ]; then
    mkdir "$output/sanitizer-logs"
    cp "$build/sanitizer-coverage.txt" "$output/sanitizer-coverage.txt"
    case "$sanitizer" in
        address) printf 'ASAN_OPTIONS=%s\n' "$ASAN_OPTIONS" ;;
        undefined) printf 'UBSAN_OPTIONS=%s\n' "$UBSAN_OPTIONS" ;;
    esac >"$output/sanitizer-options.txt"
fi

# Check the version after applying options for the instrumented pg_config.
{
    test "$("$PG_CONFIG" --version)" = "$expected_version"
} >>"$output/inputs.log" 2>&1
cp "$build/manifest.txt" "$output/manifest.txt"

pgbin=$("$PG_CONFIG" --bindir)
printf 'FAIL\n' >"$output/functional.status"
if [ "$sanitizer" != none ]; then
    printf 'FAIL\n' >"$output/sanitizer.status"
fi
(
    "$pgbin/initdb" --no-sync --no-locale --encoding=UTF8 --auth=trust -D "$output/install-data"
    mkdir -m 700 "$output/install-socket"
    "$pgbin/pg_ctl" -D "$output/install-data" -l "$output/install-postmaster.log" -w start \
        -o "-k $output/install-socket -c listen_addresses= -c shared_preload_libraries=pg_duckdb,pg_qi -c duckdb.enable_external_access=off"
    trap '"$pgbin/pg_ctl" -D "$output/install-data" -m fast -w stop' EXIT
    result=$("$pgbin/psql" -XAtq -v ON_ERROR_STOP=1 -h "$output/install-socket" postgres <<'SQL'
CREATE EXTENSION pg_duckdb;
CREATE EXTENSION pg_qi;
SHOW pg_qi.routing_mode;
SELECT extversion FROM pg_extension WHERE extname = 'pg_qi';
SQL
    )
    expected_version=$(awk -F= '$1 == "sql_extension_version" { print $2 }' "$build/manifest.txt")
    printf '%s\n' "$result"
    test "$result" = "$(printf 'off\n%s' "$expected_version")"
) >"$output/install.log" 2>&1

suite="$root/tests/phase7/select_carrier"
bash "$suite/check.sh" "$output/carrier" >"$output/carrier.log" 2>&1
bash "$suite/check_provider.sh" "$output/provider" >"$output/provider.log" 2>&1
bash "$suite/check_qualified.sh" "$output/qualified" >"$output/qualified.log" 2>&1

# The measured-site fixture requires a finite 3 GiB virtual address limit.
# AddressSanitizer reserves a much larger shadow, so it only runs the
# qualified lab and the supported PGSS no-site chain.
if [ "$sanitizer" != address ]; then
    printf 'FAIL\n' >"$output/stats-confidence.status"
    bash "$suite/check_measured_stats.sh" "$output/stats-reference" reference >"$output/stats-reference.log" 2>&1
    bash "$suite/check_measured_stats.sh" "$output/stats-fixture" fixture >"$output/stats-fixture.log" 2>&1
    printf 'PASS\n' >"$output/stats-confidence.status"
fi
bash "$root/tests/phase7/pgss_probe/check.sh" "$output/pgss" >"$output/pgss.log" 2>&1

if [ "$sanitizer" != none ]; then
    report=$(find "$output/sanitizer-logs" -type f -size +0c -print -quit)
    if [ -n "$report" ]; then
        printf 'Sanitizer report %s\n' "$report" >&2
        exit 1
    fi
    printf 'PASS\n' >"$output/sanitizer.status"
fi
printf 'PASS\n' >"$output/functional.status"

if [ "${BETA_MEASURE:-0}" = 1 ]; then
    printf 'FAIL\n' >"$output/measurement.status"
    provider_cc=$(sed -n 's/^pg_duckdb_cc=//p' "$build/manifest.txt")
    provider_cxx=$(sed -n 's/^pg_duckdb_cxx=//p' "$build/manifest.txt")
    {
        test -n "$provider_cc"
        test -n "$provider_cxx"
        grep -Fx "pg_duckdb_cc_version=$("$provider_cc" --version | sed -n '1p')" "$build/manifest.txt"
        grep -Fx "pg_duckdb_cxx_version=$("$provider_cxx" --version | sed -n '1p')" "$build/manifest.txt"
    } >"$output/measurement-compilers.log" 2>&1
    qualify_measurement() {
        local family=$1 subdir=$2 name=$3 measured
        measured=$(PGQI_SITE_FAMILY="$family" PGQI_SITE_RECEIPT="$output/$name-directory.txt" \
            PG_DUCKDB_CC="$provider_cc" PG_DUCKDB_CXX="$provider_cxx" \
            bash "$root/tools/phase7/select_site/prepare.sh" "$build/prefix" "$PG_DUCKDB_SOURCE" \
            "$output/$subdir" 2>"$output/prepare-$name.log") || return
        test "$measured" = "$(cat "$output/$name-directory.txt")" || return
        bash "$measured/run-all.sh" >"$output/$name.log" 2>&1
    }
    qualify_measurement grouped measure-grouped grouped-measurement
    qualify_measurement triple measure measurement
    printf 'PASS\n' >"$output/measurement.status"
fi

printf 'Qualified beta PASS %s\n' "$revision" | tee "$output/result.txt"
