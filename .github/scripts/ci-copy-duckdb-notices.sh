#!/usr/bin/env bash
set -euo pipefail

duckdb=${1:?pinned DuckDB source directory is required}
output=${2:?DuckDB notices output directory is required}
root=$(cd "$(dirname "$0")/../.." && pwd)
source "$root/deps/pg_duckdb.env"
test "$(git -C "$duckdb" rev-parse HEAD)" = "$DUCKDB_SHA"
mkdir -p "$output"

git -C "$duckdb" ls-files -z -- LICENSE third_party extension |
    while IFS= read -r -d '' path; do
        name=${path##*/}
        case "${name,,}" in
            license*|licence*|copying*|copyright*|notice*)
                install -D -m 644 -- "$duckdb/$path" "$output/$path"
                ;;
        esac
    done
test -s "$output/LICENSE"
cp -r "$root/providers/pg_duckdb/notices/duckdb-data" "$output/"
