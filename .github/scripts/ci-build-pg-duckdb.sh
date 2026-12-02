#!/usr/bin/env bash

set -euo pipefail

major=${1:?PostgreSQL major version is required}
repo_dir=$(cd "$(dirname "$0")/../.." && pwd)
pg_duckdb_sha=${PG_DUCKDB_SHA:-}
duckdb_sha=${DUCKDB_SHA:-}
source "$repo_dir/deps/pg_duckdb.env"
pg_duckdb_sha=${pg_duckdb_sha:-$PG_DUCKDB_SHA}
duckdb_sha=${duckdb_sha:-$DUCKDB_SHA}
build_mode=${PG_DUCKDB_BUILD_MODE:-source}
variant=${PG_DUCKDB_VARIANT:-stock}
duckdb_version=${DUCKDB_VERSION:-v1.5.4}
archive_sha=${DUCKDB_ARCHIVE_SHA256:-838d98a85e697bab9935010c88a8c67d3312ccedcab4cb4a0ba01da65113bb70}
work_dir=${RUNNER_TEMP:?RUNNER_TEMP is required}/pg_duckdb-$major
archive=${RUNNER_TEMP}/libduckdb-${duckdb_version}.zip
extract_dir=${RUNNER_TEMP}/libduckdb-${duckdb_version}
built_duckdb=$work_dir/third_party/duckdb/build/release/src/libduckdb.so
cached_duckdb=$RUNNER_TEMP/duckdb-cache/libduckdb.so
hash_tool=$repo_dir/.github/scripts/ci-sha256.sh
build_options=(DUCKDB_GEN=ninja "DUCKDB_CC=${DUCKDB_CC:-clang}" "DUCKDB_CXX=${DUCKDB_CXX:-clang++}")
if [ -n "${PG_DUCKDB_SANITIZER:-}" ]; then
    if [ "$build_mode" = prebuilt ]; then
        echo "prebuilt DuckDB does not support PG_DUCKDB_SANITIZER" >&2
        exit 2
    fi
    build_options+=("DUCKDB_SANITIZER=$PG_DUCKDB_SANITIZER")
fi
export PG_CONFIG=${PG_CONFIG:-"/usr/lib/postgresql/$major/bin/pg_config"}

case "$variant" in
    stock)
        git clone https://github.com/duckdb/pg_duckdb.git "$work_dir"
        git -C "$work_dir" checkout "$pg_duckdb_sha"
        ;;
    qualified)
        test "$pg_duckdb_sha" = "$PG_DUCKDB_SHA" && test "$duckdb_sha" = "$DUCKDB_SHA" || {
            echo 'Qualified provider requires the source pins in deps/pg_duckdb.env' >&2
            exit 2
        }
        mkdir "$work_dir"
        git -C "$work_dir" init -q
        git -C "$work_dir" fetch --depth=1 https://github.com/duckdb/pg_duckdb.git "$pg_duckdb_sha"
        git -C "$work_dir" checkout --detach FETCH_HEAD
        ;;
    *)
        echo "unsupported provider variant: $variant" >&2
        exit 2
        ;;
esac
test "$(git -C "$work_dir" rev-parse HEAD)" = "$pg_duckdb_sha"
if [ "$variant" = qualified ]; then
    export LC_ALL=C
    git -C "$work_dir" -c user.name='pg_qi build' -c user.email=build@invalid.example \
        -c core.hooksPath=/dev/null am --committer-date-is-author-date \
        "$repo_dir"/providers/pg_duckdb/patches/*.patch
    actual_tree=$(git -C "$work_dir" rev-parse 'HEAD^{tree}')
    if [ "$actual_tree" != "$PG_DUCKDB_QUALIFIED_TREE" ]; then
        printf 'Qualified provider tree %s differs from pinned tree %s\n' \
            "$actual_tree" "$PG_DUCKDB_QUALIFIED_TREE" >&2
        exit 2
    fi
    bash "$repo_dir/scripts/beta/check-provider-headers.sh" "$work_dir"
    printf 'PG_DUCKDB_QUALIFIED_TREE=%s\n' "$actual_tree"
    git -C "$work_dir" submodule update --depth=1 --init --recursive
else
    git -C "$work_dir" submodule update --init --recursive
fi
test "$(git -C "$work_dir/third_party/duckdb" rev-parse HEAD)" = "$duckdb_sha"

case "$build_mode" in
    source)
        ;;
    duckdb-only)
        make -C "$work_dir" -j2 "${build_options[@]}" duckdb
        install -D "$built_duckdb" "$cached_duckdb"
        exit 0
        ;;
    cached)
        expected_duckdb_sha=${DUCKDB_LIBRARY_SHA256:?The shared DuckDB library SHA-256 is required}
        test "$(bash "$hash_tool" "$cached_duckdb")" = "$expected_duckdb_sha"
        install -D "$cached_duckdb" "$built_duckdb"
        ;;
    prebuilt)
        mkdir -p "$(dirname "$built_duckdb")"
        if [ "$variant" = qualified ]; then
            asset=duckdb-shared-libs-linux-amd64.tar.gz
            archive_dir=${DUCKDB_QUALIFIED_DOWNLOADS:-$RUNNER_TEMP}
            archive=$archive_dir/$asset
            mkdir -p "$archive_dir"
            if [ ! -f "$archive" ]; then
                download=$(mktemp "$archive_dir/$asset.XXXXXXXX")
                curl --fail --location --retry 3 \
                    "https://github.com/duckdb/duckdb/releases/download/$DUCKDB_QUALIFIED_RELEASE/$asset" \
                    --output "$download"
                printf '%s  %s\n' "$DUCKDB_QUALIFIED_ARCHIVE_SHA256" "$download" | sha256sum --check
                mv "$download" "$archive"
            fi
            printf '%s  %s\n' "$DUCKDB_QUALIFIED_ARCHIVE_SHA256" "$archive" | sha256sum --check
            tar -xOzf "$archive" libduckdb.so >"$built_duckdb"
            test -s "$built_duckdb"
        else
            curl --fail --location \
                "https://github.com/duckdb/duckdb/releases/download/$duckdb_version/libduckdb-linux-amd64.zip" \
                --output "$archive"
            echo "$archive_sha  $archive" | sha256sum --check
            mkdir -p "$extract_dir"
            unzip -q "$archive" -d "$extract_dir"
            cp "$extract_dir/libduckdb.so" "$built_duckdb"
        fi
        build_options=()
        ;;
    *)
        echo "unsupported PG_DUCKDB_BUILD_MODE: $build_mode" >&2
        exit 2
        ;;
esac

if [ -n "${PG_DUCKDB_CC:-}" ] || [ -n "${PG_DUCKDB_CXX:-}" ]; then
    build_options+=("CC=${PG_DUCKDB_CC:?Both provider compilers are required}"
                   "CXX=${PG_DUCKDB_CXX:?Both provider compilers are required}")
fi
make -C "$work_dir" -j2 "${build_options[@]}"
install_make=(make)
if [ ! -w "$("$PG_CONFIG" --pkglibdir)" ] || [ ! -w "$("$PG_CONFIG" --sharedir)/extension" ]; then
    install_make=(sudo --preserve-env=PG_CONFIG make)
fi
"${install_make[@]}" -C "$work_dir" install "${build_options[@]}"

installed_pg_duckdb=$($PG_CONFIG --pkglibdir)/pg_duckdb.so
built_pg_duckdb=$work_dir/pg_duckdb.so
installed_duckdb=$($PG_CONFIG --pkglibdir)/libduckdb.so
test -f "$built_pg_duckdb" -a -f "$installed_pg_duckdb"
test -f "$built_duckdb" -a -f "$installed_duckdb"
built_pg_duckdb_sha=$(bash "$hash_tool" "$built_pg_duckdb")
installed_pg_duckdb_sha=$(bash "$hash_tool" "$installed_pg_duckdb")
built_duckdb_sha=$(bash "$hash_tool" "$built_duckdb")
installed_duckdb_sha=$(bash "$hash_tool" "$installed_duckdb")
test "$built_pg_duckdb_sha" = "$installed_pg_duckdb_sha"
test "$built_duckdb_sha" = "$installed_duckdb_sha"
if [ "$build_mode" = cached ]; then
    test "$built_duckdb_sha" = "$expected_duckdb_sha"
    printf 'Shared DuckDB library SHA-256 %s\n' "$built_duckdb_sha"
fi

printf 'PG_DUCKDB_SHA=%s\nDUCKDB_SHA=%s\n' "$pg_duckdb_sha" "$duckdb_sha"
if [ -n "${GITHUB_ENV:-}" ]; then
    printf 'PG_DUCKDB_SHA=%s\nDUCKDB_SHA=%s\n' "$pg_duckdb_sha" "$duckdb_sha" >>"$GITHUB_ENV"
fi
