#!/usr/bin/env bash
# Prepares one measurement directory for the exact binaries installed in a PostgreSQL prefix.
# Usage: prepare.sh PG_PREFIX PG_DUCKDB_SOURCE WORK_ROOT [PGSS_TRACK PGSS_TRACK_PLANNING]
# PG_PREFIX holds the pg_qi, pg_duckdb and libduckdb builds to measure. PG_DUCKDB_SOURCE is the
# built provider tree, used for the attestation-only variant of the A/B/A check. Each attempt keeps
# its own database, provider variant and evidence under WORK_ROOT. The new directory is printed on stdout.
# PGQI_SITE_FAMILY=grouped prepares the separately calibrated PQ-98 family.
set -euo pipefail
prefix=$(realpath "${1:?PostgreSQL prefix}")
provider=$(realpath "${2:?pg_duckdb source tree}")
work_root=${3:?work root}
template=$(cd "$(dirname "$0")" && pwd)
qi=$(cd "$template/../../.." && pwd)
pg_config="$prefix/bin/pg_config"
pgbin="$("$pg_config" --bindir)"
pglib="$("$pg_config" --pkglibdir)"
family=${PGQI_SITE_FAMILY:-triple}
case "$family" in
    triple)
        relation=comparison_heap; fixture=comparison-heap.sql
        proof=comparison-heap-proof.sql; catalog=seal-catalog.sql; identity=seal-identity.sql ;;
    grouped)
        relation=grouped_heap; fixture=grouped-heap.sql
        proof=grouped-heap-proof.sql; catalog=grouped-seal-catalog.sql; identity=grouped-seal-identity.sql ;;
    *) printf 'Unknown measured family %s\n' "$family" >&2; exit 2 ;;
esac
monitor_track=${4:-}
monitor_planning=${5:-}
monitor_suffix=""
monitor_options=""
monitor_binary=""
monitor_files=()
if [[ -n "$monitor_track" || -n "$monitor_planning" ]]; then
    if [[ "$family" == grouped ]]; then
        printf 'The grouped measurement protocol covers the unmonitored profile.\n' >&2
        exit 2
    fi
    case "$monitor_track/$monitor_planning" in
        top/off|top/on|all/off|all/on) ;;
        *) printf 'Expected pg_stat_statements track=top/all and track_planning=on/off\n' >&2; exit 2 ;;
    esac
    test "$("$pg_config" --version)" = 'PostgreSQL 18.7'
    monitor_binary="$pglib/pg_stat_statements.so"
    test -f "$monitor_binary"
    monitor_files+=("$monitor_binary")
    monitor_suffix=",pg_stat_statements"
    monitor_options="-c compute_query_id=on -c pg_stat_statements.track=$monitor_track -c pg_stat_statements.track_planning=$monitor_planning -c pg_stat_statements.track_utility=on -c pg_stat_statements.max=5000 -c pg_stat_statements.save=on"
fi
mkdir -p -m 700 "$work_root" "$work_root/perf"
work_root=$(realpath "$work_root")
dir=$(mktemp -d "$work_root/perf/b.XXXXXX")
chmod 700 "$dir"
# Record the isolated site as soon as it exists, even if preparation fails.
if [[ -n ${PGQI_SITE_RECEIPT:-} ]]; then
    (set -o noclobber; printf '%s\n' "$dir" >"$PGQI_SITE_RECEIPT")
fi
printf 'Measurement evidence %s\n' "$dir" >&2
data_root="$dir/bench"
cp "$template"/{Makefile,qi_measured_site.c,site_affinity.h,site_scope.h,site_measurement_seal.h,seal_binding.py,wait-seal.sh,check-server-log.sh,stop-sealed.sh,measurement_plan.py,margin_evidence.py,session_load.py,measure.py,fit.py,report.py,gates.py,cache-files.sql,fixture-windows.h,run.sh,run-all.sh,check-lifecycle.sh,check-instances.sh,check-replacement.sh,check-gates.sh,check-pgss.sh,check-seal.sh,fit-protocol.txt,point-reads.sh,point-reads.py,point-reads.json} "$dir/"
# Keep the established working evidence filenames. The selected family and
# exact source-specific proofs are bound to the stopped heap's seal.
cp "$template/$proof" "$dir/comparison-heap-proof.sql"
cp "$template/$catalog" "$dir/seal-catalog.sql"
cp "$template/$identity" "$dir/seal-identity.sql"
cp "$template/$fixture" "$dir/fixture.sql"
cp "$qi/tests/phase7/select_carrier/grouped_subject.py" "$dir/"
cp "$template/"{check-identity.py,check-identity.sh} "$dir/"
printf '%s\n' "$family" >"$dir/family.txt"
if [[ "$family" == grouped ]]; then
    cp "$template/grouped-cache-files.sql" "$dir/cache-files.sql"
fi
(cd "$dir" && sha256sum family.txt fixture.sql grouped_subject.py measure.py measurement_plan.py fit.py report.py \
    cache-files.sql Makefile qi_measured_site.c site_affinity.h site_scope.h fixture-windows.h run.sh \
    site_measurement_seal.h seal_binding.py comparison-heap-proof.sql seal-catalog.sql seal-identity.sql \
    check-identity.py check-identity.sh check-seal.sh fit-protocol.txt run-all.sh margin_evidence.py session_load.py \
    gates.py check-lifecycle.sh check-instances.sh check-replacement.sh check-gates.sh check-pgss.sh \
    point-reads.sh point-reads.py point-reads.json wait-seal.sh stop-sealed.sh check-server-log.sh) >"$dir/prepared-workload.sha256"
mkdir -m 700 "$dir/socket" "$dir/include"
cp -r "$qi/src/include/pg_qi" "$dir/include/"

# Same-ABI provider variant whose only change is the attestation string.
version=$(git -C "$provider" rev-parse --short HEAD)
variant="$dir/variant"
mkdir -p "$variant/third_party"
(
    cp -r "$provider"/{src,include,sql,Makefile,Makefile.global,pg_duckdb.control} "$variant/"
    cp -p "$provider/third_party/pg_duckdb_extensions.cmake" "$variant/third_party/"
    ln -s "$provider/third_party/duckdb" "$variant/third_party/duckdb"
    # The Makefile's DuckDB rule must see the shared library as current and leave it alone.
    mkdir -p "$variant/.git/modules/third_party/duckdb"
    touch -d '2000-01-01' "$variant/.git/modules/third_party/duckdb/HEAD"
    test "$variant/third_party/pg_duckdb_extensions.cmake" -ot "$provider/third_party/duckdb/build/release/src/libduckdb.so"
    sha256sum "$provider/third_party/duckdb/build/release/src/libduckdb.so" >"$variant/engine.sha256"
    find "$variant/src" \( -name "*.o" -o -name "*.bc" \) -delete
    current=$(strings "$pglib/pg_duckdb.so" | grep -E '^pg_duckdb\.local_select\.[0-9]+$')
    next="pg_duckdb.local_select.$(( ${current##*.} + 1 ))"
    sed -i "s/\"$current\"/\"$next\"/" "$variant/src/pgduckdb_local_read.cpp"
    diff -u "$provider/src/pgduckdb_local_read.cpp" "$variant/src/pgduckdb_local_read.cpp" >"$variant/attestation-change.diff" || true
    build_options=("PG_CONFIG=$pg_config" "PG_DUCKDB_VERSION=$version")
    if [ -n "${PG_DUCKDB_CC:-}" ] || [ -n "${PG_DUCKDB_CXX:-}" ]; then
        build_options+=("CC=${PG_DUCKDB_CC:?Both provider compilers are required}"
                       "CXX=${PG_DUCKDB_CXX:?Both provider compilers are required}")
    fi
    make -C "$variant" -j4 "${build_options[@]}" pg_duckdb.so >"$variant/build.log" 2>&1
    sha256sum -c "$variant/engine.sha256" >"$variant/engine-verified.txt"
    sha256sum "$variant/pg_duckdb.so" >"$variant/binaries.sha256"
)

# One synthetic heap shared by the phases of this attempt.
(
    mkdir -p -m 700 "$data_root" "$data_root/socket"
    "$pgbin/initdb" --no-sync --no-locale --encoding=UTF8 --auth=trust -D "$data_root/data" >"$data_root/initdb.log"
    "$pgbin/pg_ctl" -D "$data_root/data" -l "$data_root/setup-postmaster.log" -w start \
        -o "-k $data_root/socket -c listen_addresses= -c autovacuum=off -c shared_preload_libraries=pg_duckdb,pg_qi${monitor_suffix} $monitor_options -c duckdb.enable_external_access=off -c duckdb.autoinstall_known_extensions=off -c duckdb.autoload_known_extensions=off" >/dev/null
    trap '"$pgbin/pg_ctl" -D "$data_root/data" -m fast -w stop >>"$data_root/cleanup.log"' EXIT
    "$pgbin/psql" -XqAt -v ON_ERROR_STOP=1 -h "$data_root/socket" postgres \
        -f "$dir/fixture.sql" >"$data_root/setup.log" 2>&1
    if [[ -n "$monitor_binary" ]]; then
        "$pgbin/psql" -XqAt -v ON_ERROR_STOP=1 -h "$data_root/socket" postgres \
            -c 'CREATE EXTENSION pg_stat_statements' >>"$data_root/setup.log" 2>&1
    fi
    # Verify the logical data independently of the loader, and capture the exact
    # statistics that the subsequent phases must retain. There is one setup
    # client and no concurrent maintenance or writers.
    "$pgbin/psql" -XqAt -v ON_ERROR_STOP=1 -h "$data_root/socket" postgres \
        -c 'SET search_path=pg_catalog' -c 'BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY' \
        -f "$dir/comparison-heap-proof.sql" -f "$dir/seal-catalog.sql" \
        -f "$dir/seal-identity.sql" -c COMMIT >"$dir/seal-probe.txt"
    "$pgbin/psql" -XqAt -v ON_ERROR_STOP=1 -h "$data_root/socket" postgres \
        -c CHECKPOINT >>"$data_root/setup.log" 2>&1
    "$pgbin/pg_ctl" -D "$data_root/data" -m fast -w stop >>"$data_root/cleanup.log"
    trap - EXIT
    printf 'Data directory created by tools/phase7/select_site/prepare.sh. %s has 2,100,000 rows with ids 1..2100000, frozen and analysed. Exact input is fixture.sql.\n' "$relation" >"$data_root/manifest.txt"
)

# Hash the stopped, checkpointed main fork. The guard verifies it again under
# an exclusive lock before it makes the measurement seal available.
python3 "$dir/seal_binding.py" "$dir" "$data_root/data"
(cd "$dir" && sha256sum seal-binding.json site-binding.h seal-probe.txt \
    comparison-heap-proof.sql seal-catalog.sql seal-identity.sql >prepared-seal.sha256)

build_id() { readelf -n "$1" | awk '/Build ID:/ && !seen++ {print $3}'; }
read -r valid_from expires_at < <(python3 -c 'import time; n = int((time.time() - 946684800) * 1e6); print(n - 60_000_000, n + 12 * 3600 * 1_000_000)')
{
    printf '#define SITE_MEASURED_BINDING 1\n'
    printf '#define SITE_POSTGRES_BUILD "%s"\n' "$(build_id "$pgbin/postgres")"
    printf '#define SITE_ROUTER_BUILD "%s"\n' "$(build_id "$pglib/pg_qi.so")"
    printf '#define SITE_PROVIDER_BUILD "%s"\n' "$(build_id "$pglib/pg_duckdb.so")"
    printf '#define SITE_ENGINE_BUILD "%s"\n' "$(build_id "$pglib/libduckdb.so")"
    printf '#define SITE_PROVIDER_ATTESTATION "%s"\n' "$(strings "$pglib/pg_duckdb.so" | grep -E '^pg_duckdb\.local_select\.[0-9]+$')"
    printf '#define SITE_VALID_FROM INT64CONST(%s)\n#define SITE_EXPIRES_AT INT64CONST(%s)\n' "$valid_from" "$expires_at"
    if [[ -n "$monitor_binary" ]]; then
        pgss_build=$(build_id "$monitor_binary")
        test -n "$pgss_build"
        printf '#define SITE_PGSS_BUILD "%s"\n#define SITE_MONITOR_PROFILE QI_MONITOR_PGSS_%s_%s\n' \
            "$pgss_build" "${monitor_track^^}" "${monitor_planning^^}"
    fi
} >"$dir/build_ids.h"
printf 'PREFIX=%q\nDATA=%q\nQI_SRC=%q\nVARIANT_PROVIDER=%q\n' \
    "$prefix" "$data_root/data" "$qi" "$variant/pg_duckdb.so" >"$dir/env.sh"
printf 'FAMILY=%q\nRELATION=%q\n' "$family" "$relation" >>"$dir/env.sh"
printf 'MONITOR_TRACK=%q\nMONITOR_PLANNING=%q\nMONITOR_SUFFIX=%q\nMONITOR_OPTIONS=%q\nMONITOR_BINARY=%q\n' \
    "$monitor_track" "$monitor_planning" "$monitor_suffix" "$monitor_options" "$monitor_binary" >>"$dir/env.sh"
{
    if [ -e "$qi/.git" ]; then
        printf 'pg_qi %s\n' "$(git -C "$qi" log -1 --format='%H %s')"
        printf 'pg_qi status [%s]\n' "$(git -C "$qi" status --porcelain | tr '\n' ' ')"
    else
        [[ ${PG_QI_BUILD_ID:-} =~ ^[0-9a-f]{40}$ ]]
        printf 'pg_qi %s (source export)\n' "$PG_QI_BUILD_ID"
    fi
    printf 'pg_duckdb %s\n' "$(git -C "$provider" log -1 --format='%H %s')"
    printf 'DuckDB %s\n' "$(git -C "$provider/third_party/duckdb" log -1 --format='%H %s')"
    printf 'pg_duckdb status [%s]\n' "$(git -C "$provider" status --porcelain | tr '\n' ' ')"
    if [[ -n "$monitor_binary" ]]; then
        printf 'pg_stat_statements %s, track=%s, track_planning=%s\n' \
            "$(build_id "$monitor_binary")" "$monitor_track" "$monitor_planning"
    fi
    printf 'host %s, %s CPUs, %s MiB memory, %s\n' "$(uname -srm)" "$(nproc)" "$(awk '/MemTotal/ {print int($2 / 1024)}' /proc/meminfo)" "$(ldd --version | head -n 1)"
} >"$dir/revisions.txt"
sha256sum "$pgbin/postgres" "$pglib/"{pg_qi.so,pg_duckdb.so,libduckdb.so} "$variant/pg_duckdb.so" "${monitor_files[@]}" >"$dir/prepared-binaries.sha256"
echo "$dir"
