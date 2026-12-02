#!/usr/bin/env bash
set -euo pipefail

provider=${1:?pg_duckdb source checkout is required}
root=$(cd "$(dirname "$0")/../.." && pwd)
for header in qi_select_provider.h qi_loaded_build_id.h pgduckdb_local_types.h pgduckdb_local_operators.h; do
    cmp "$provider/include/pgduckdb/$header" "$root/src/include/pg_qi/$header"
done
cmp <(sed 's@pgduckdb/pgduckdb_local_types.h@pg_qi/pgduckdb_local_types.h@' \
    "$provider/include/pgduckdb/pgduckdb_local_read.h") "$root/src/include/pg_qi/pgduckdb_local_read.h"
