#!/usr/bin/env bash
set -euo pipefail
umask 077

output=${1:?path to a new build directory is required}
revision=${2:?exact pg_qi source commit is required}
root=$(cd "$(dirname "$0")/../.." && pwd)
[[ $revision =~ ^[0-9a-f]{40}$ && $revision != 0000000000000000000000000000000000000000 ]]
test "$(uname -sm)" = 'Linux x86_64'
if [ -e "$root/.git" ]; then
    test "$(git -C "$root" rev-parse HEAD)" = "$revision"
    test -z "$(git --no-optional-locks -C "$root" status --porcelain --untracked-files=normal)"
fi

mkdir -- "$output"
output=$(realpath "$output")
trap 'printf "%s\n" "$?" > "$output/build.exit"' EXIT
mkdir "$output"/{upstream,logs}
export RUNNER_TEMP=$output/upstream
export PG_SOURCE_PREFIX=$output/prefix
export PG_SOURCE_WITH_CONTRIB=1
export PG_CONFIG=$PG_SOURCE_PREFIX/bin/pg_config
export PG_QI_BUILD_ID=$revision PG_QI_TESTING=0
unset PG18_SHA
source "$root/.github/scripts/ci-postgresql-pin.sh" 18
source "$root/deps/pg_duckdb.env"

sanitizer=${BETA_SANITIZER:-none}
clang_version=${CLANG_VERSION:-18}
# Use the qualified C++ toolchain for the provider at the pinned DuckDB ABI.
# The PostgreSQL compiler and the embedded DuckDB compiler are selected separately.
export PG_DUCKDB_CC=clang-$clang_version PG_DUCKDB_CXX=clang++-$clang_version
command -v "$PG_DUCKDB_CC" >/dev/null
command -v "$PG_DUCKDB_CXX" >/dev/null
export PG_DUCKDB_VARIANT=qualified PG_DUCKDB_BUILD_MODE=prebuilt
unset PG_DUCKDB_SANITIZER
sanitizer_symbol=
case "$sanitizer" in
    none) ;;
    address)
        export PG_DUCKDB_BUILD_MODE=source
        export DUCKDB_CC=$PG_DUCKDB_CC DUCKDB_CXX=$PG_DUCKDB_CXX
        export PG_DUCKDB_SANITIZER=address
        export ASAN_OPTIONS=${ASAN_OPTIONS:-detect_leaks=0:abort_on_error=1:detect_stack_use_after_return=0}
        sanitizer_symbol='__asan_report_(load|store)'
        ;;
    undefined)
        export UBSAN_OPTIONS=${UBSAN_OPTIONS:-print_stacktrace=1:abort_on_error=1}
        sanitizer_symbol='__ubsan_handle_'
        ;;
    *) printf 'Unsupported sanitizer %s\n' "$sanitizer" >&2; exit 2 ;;
esac

(
    cd "$root"
    find .github/scripts deps providers scripts/beta src sql tests/phase7/select_carrier tests/phase7/pgss_probe tools/phase7/select_site \
        -type f ! -name '*.o' ! -name '*.bc' ! -name '*.so' ! -path '*/__pycache__/*' -print0 |
        LC_ALL=C sort -z | xargs -0 sha256sum
    sha256sum Makefile pg_qi.control tests/phase7/feedback_clock_contract.c \
        tests/phase7/verify_feedback_clock.sh
) >"$output/sources.sha256"

bash "$root/.github/scripts/ci-build-postgresql-source.sh" 18 "$sanitizer" >"$output/logs/postgres.log" 2>&1
export PG_QI_POSTGRES_BUILD_ID
PG_QI_POSTGRES_BUILD_ID=$(bash "$root/.github/scripts/ci-postgres-build-id.sh" 18 "$source_sha")
bash "$root/.github/scripts/ci-build-pg-duckdb.sh" 18 >"$output/logs/provider.log" 2>&1
(cd "$root" && bash .github/scripts/ci-build-install-pg-qi.sh 18 "$output/logs/pg_qi")

provider=$RUNNER_TEMP/pg_duckdb-18
pgbin=$("$PG_CONFIG" --bindir)
pglib=$("$PG_CONFIG" --pkglibdir)
[[ $pgbin == "$PG_SOURCE_PREFIX/"* && $pglib == "$PG_SOURCE_PREFIX/"* ]]
libraries=("$pglib/pg_qi.so" "$pglib/pg_duckdb.so" "$pglib/libduckdb.so" "$pglib/pg_stat_statements.so")
if [ -n "$sanitizer_symbol" ]; then
    verify_instrumentation() {
        local label=$1 path=$2 symbols="$output/logs/$1-sanitizer-imports.txt"
        nm --undefined-only "$path" >"$symbols"
        grep -Eq "$sanitizer_symbol" "$symbols"
        printf '%s=%s\n' "$label" "$sanitizer"
    }
    {
        verify_instrumentation postgres "$RUNNER_TEMP/postgresql-18-build/src/backend/executor/execMain.o"
        verify_instrumentation pg_qi "$pglib/pg_qi.so"
        verify_instrumentation pg_duckdb "$pglib/pg_duckdb.so"
        verify_instrumentation auto_explain "$pglib/auto_explain.so"
        verify_instrumentation pg_stat_statements "$pglib/pg_stat_statements.so"
        if [ "$sanitizer" = address ]; then
            verify_instrumentation duckdb "$pglib/libduckdb.so"
        else
            printf 'duckdb=prebuilt\n'
        fi
    } >"$output/sanitizer-coverage.txt"
fi
(
    cd "$output"
    sha256sum "${pgbin#"$output/"}/postgres" "${pglib#"$output/"}/"{pg_qi.so,pg_duckdb.so,libduckdb.so,auto_explain.so,pg_stat_statements.so}
) >"$output/install.sha256"
(
    printf 'pg_qi_revision=%s\n' "$revision"
    printf 'sql_extension_version=%s\n' "$(sed -n "s/^default_version = '\(.*\)'$/\1/p" "$root/pg_qi.control")"
    printf 'postgres_version=%s\npostgres_source=%s\npostgres_build_identity=%s\n' \
        "$("$PG_CONFIG" --version)" "$source_sha" "$PG_QI_POSTGRES_BUILD_ID"
    version="$("$PG_CONFIG" --configure)"
    printf 'postgres_configure=%s\n' "${version//"$output"/\<build\>}"
    printf 'postgres_pkglibdir=%s\n' "${pglib#"$output/"}"
    printf 'pg_duckdb_source=%s\npg_duckdb_patch_tree=%s\nduckdb_source=%s\n' \
        "$PG_DUCKDB_SHA" "$(git -C "$provider" rev-parse 'HEAD^{tree}')" "$DUCKDB_SHA"
    printf 'duckdb_build_mode=%s\nsanitizer=%s\n' "$PG_DUCKDB_BUILD_MODE" "$sanitizer"
    if [ "$PG_DUCKDB_BUILD_MODE" = prebuilt ]; then
        printf 'duckdb_archive=%s/duckdb-shared-libs-linux-amd64.tar.gz\nduckdb_archive_sha256=%s\n' \
            "$DUCKDB_QUALIFIED_RELEASE" "$DUCKDB_QUALIFIED_ARCHIVE_SHA256"
    fi
    printf 'platform=%s\nlibc=%s\npostgres_compiler=%s\n' \
        "$(uname -smr)" "$(getconf GNU_LIBC_VERSION)" "$("$PG_CONFIG" --cc)"
    # shellcheck source=/dev/null
    source /etc/os-release
    printf 'distribution=%s\n' "$PRETTY_NAME"
    printf 'compiler_version=%s\n' "$("$("$PG_CONFIG" --cc)" --version | sed -n '1p')"
    printf 'pg_duckdb_cc=%s\npg_duckdb_cxx=%s\n' "$PG_DUCKDB_CC" "$PG_DUCKDB_CXX"
    printf 'pg_duckdb_cc_version=%s\n' "$("$PG_DUCKDB_CC" --version | sed -n '1p')"
    printf 'pg_duckdb_cxx_version=%s\n' "$("$PG_DUCKDB_CXX" --version | sed -n '1p')"
    printf 'ld=%s\n' "$(ld --version | sed -n '1p')"
    for binary in "$pgbin/postgres" "${libraries[@]}"; do
        elf_id=$(readelf -n "$binary" | awk '/Build ID:/ && !seen++ { print $3 }')
        [[ $elf_id =~ ^[a-f0-9]{16,128}$ ]]
        printf '%s_elf_build_id=%s\n' "${binary##*/}" "$elf_id"
        ldd "$binary" >"$output/logs/ldd-${binary##*/}.txt"
        if grep -F 'not found' "$output/logs/ldd-${binary##*/}.txt"; then exit 1; fi
    done
) >"$output/manifest.txt"

printf 'Build manifest %s\n' "$output/manifest.txt"
