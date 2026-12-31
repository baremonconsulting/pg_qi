#!/usr/bin/env bash
set -euo pipefail

output=${1:?private test directory is required}
config=${PG_CONFIG:?pg_config of the private installed build is required}
provider=${PG_DUCKDB_SOURCE:?patched provider source directory is required}
site=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=witness.sh
source "$site/witness.sh"
headers="$site/../../../src/include"
pgbin=$("$config" --bindir)
pglib=$("$config" --pkglibdir)

bash "$site/../../../scripts/beta/check-provider-headers.sh" "$provider"
test ! -e "$output"
mkdir -m 0700 "$output"
output=$(realpath "$output")
trap 'finish_select_suite "$?" "$pgbin" "$output"' EXIT
PG_CONFIG="$config" bash "$site/../verify_feedback_clock.sh" | tee "$output/feedback-clock.txt"
mkdir -m 0700 "$output/socket"
cp "$site/pg_qi_select_site_lab.c" "$output/"

build_id() {
    readelf -n "$1" | awk '/Build ID:/ && !seen++ {print $3}'
}
record_id() {
    local id
    id=$(build_id "$2")
    [[ $id =~ ^[a-f0-9]{16,128}$ ]]
    printf '#define %s "%s"\n' "$1" "$id"
}
{
    record_id LAB_POSTGRES_BUILD "$pgbin/postgres"
    record_id LAB_PG_QI_BUILD "$pglib/pg_qi.so"
    record_id LAB_PROVIDER_BUILD "$pglib/pg_duckdb.so"
    record_id LAB_ENGINE_BUILD "$pglib/libduckdb.so"
    attestation=$(strings "$pglib/pg_duckdb.so" | awk '/^pg_duckdb\.local_select\.[0-9]+$/')
    [[ $attestation =~ ^pg_duckdb\.local_select\.[0-9]+$ ]]
    printf '#define LAB_ATTESTATION "%s"\n' "$attestation"
} > "$output/site_build_ids.h"
cat > "$output/Makefile" <<MAKE
MODULES = pg_qi_select_site_lab
PG_CPPFLAGS += -I$headers -I.
PG_CFLAGS += -Werror
PGXS := \$(shell \$(PG_CONFIG) --pgxs)
include \$(PGXS)
MAKE
make -C "$output" PG_CONFIG="$config" all >"$output/build.log" 2>&1
# The reference measured site must build for every major, with its collecting fixture windows.
measured="$output/measured-site"
mkdir -m 0700 "$measured" "$measured/include"
cp "$site/../../../tools/phase7/select_site/"{Makefile,qi_measured_site.c,site_affinity.h,site_scope.h} "$measured/"
cp "$site/../../../tools/phase7/select_site/fixture-windows.h" "$measured/windows.h"
cp -r "$headers/pg_qi" "$measured/include/"
sed 's/^#define LAB_\(POSTGRES\|PROVIDER\|ENGINE\)_BUILD/#define SITE_\1_BUILD/; s/^#define LAB_PG_QI_BUILD/#define SITE_ROUTER_BUILD/; s/^#define LAB_ATTESTATION/#define SITE_PROVIDER_ATTESTATION/' \
    "$output/site_build_ids.h" >"$measured/build_ids.h"
printf '#define SITE_VALID_FROM INT64CONST(0)\n#define SITE_EXPIRES_AT INT64CONST(1)\n' >>"$measured/build_ids.h"
make -C "$measured" PG_CONFIG="$config" all >"$measured/build.log" 2>&1
# The pg_qi build compiles deps/pg_duckdb.env in; the control and SQL files define the installed extensions.
record_select_source pg_qi "$site/../../.." "$output/pg_qi-source.sha256" src tests/phase7/select_carrier deps sql \
    Makefile pg_qi.control pg_qi_spike_test.control
record_select_source pg_duckdb "$provider" "$output/pg_duckdb-source.sha256" src include sql Makefile Makefile.global \
    pg_duckdb.control
sha256sum "$pgbin/postgres" "$pglib/"{pg_qi.so,pg_duckdb.so,libduckdb.so} "$output/pg_qi_select_site_lab.so" \
    | tee "$output/binaries.sha256"
cat "$output/site_build_ids.h"

"$pgbin/initdb" --no-sync --no-locale --encoding=UTF8 --auth=trust -D "$output/data" >"$output/initdb.log"
# The servers run under a 3 GiB address-space limit. Under AddressSanitizer the shadow memory alone reserves
# terabytes before a server does any work, so QI_SELECT_ADDRESS_BASELINE=postmaster measures the address space of a
# started postmaster, adds the 3 GiB to it, and has the lab site grant only those 3 GiB.
baseline_mb=0
if [ "${QI_SELECT_ADDRESS_BASELINE:-}" = postmaster ]; then
    "$pgbin/pg_ctl" -D "$output/data" -l "$output/baseline.log" -w start \
        -o "-k $output/socket -c listen_addresses= -c shared_preload_libraries=pg_duckdb,$output/pg_qi_select_site_lab,pg_qi" >/dev/null
    baseline_kb=$(awk '/^VmSize:/ {print $2}' "/proc/$(head -n 1 "$output/data/postmaster.pid")/status")
    "$pgbin/pg_ctl" -D "$output/data" -m fast -w stop >/dev/null
    baseline_mb=$(( (baseline_kb + 1023) / 1024 ))
    echo "address-space baseline ${baseline_mb} MiB"
fi
address_limit_kb=$(( baseline_mb * 1024 + 3145728 ))
# Both DuckDB instances run on the backend's thread only: no worker threads and no asynchronous I/O pool. A small
# WAL limit keeps the fixture's data directory close to the size of its tables.
start_main() {
    (ulimit -v "$address_limit_kb" && "$pgbin/pg_ctl" -D "$output/data" -l "$output/postmaster.log" -w start \
        -o "-k $output/socket -c listen_addresses= -c max_wal_size=64MB -c min_wal_size=32MB -c max_connections=2 -c superuser_reserved_connections=0 -c shared_preload_libraries=pg_duckdb,$output/pg_qi_select_site_lab,pg_qi -c qi_select_test.address_baseline_mb=$baseline_mb -c duckdb.enable_external_access=off -c duckdb.autoinstall_known_extensions=off -c duckdb.autoload_known_extensions=off -c duckdb.threads=1 -c duckdb.async_threads=0 -c duckdb.max_memory=768 -c duckdb.max_workers_per_postgres_scan=0 -c duckdb.max_temp_directory_size=512MB -c duckdb.postgres_role=qi_duckdb_users")
}
start_main

"$pgbin/psql" -Xq -h "$output/socket" -v ON_ERROR_STOP=1 -v lab="$output/pg_qi_select_site_lab" postgres \
    >"$output/setup.log" 2>&1 <<'SQL'
-- The role that duckdb.postgres_role names, and a member of it that is not a superuser.
CREATE ROLE qi_duckdb_users NOLOGIN;
CREATE ROLE qi_analyst LOGIN IN ROLE qi_duckdb_users;
CREATE ROLE qi_definer_owner NOLOGIN;
CREATE EXTENSION pg_duckdb;
CREATE TABLE comparison_heap(id bigint, aa integer, ab integer, ac integer, ad integer,
                              ae integer, af integer, ag integer);
INSERT INTO comparison_heap
SELECT i, i % 2, i % 3, i % 5, i % 7, i % 11, i % 13, i % 17
  FROM generate_series(579998, 581001) AS i;
CREATE TABLE cap_left(k integer, weight integer, label varchar(32) STORAGE PLAIN COLLATE "C");
CREATE TABLE cap_right(k integer, weight integer);
CREATE TABLE cap_snapshot(k integer);
INSERT INTO cap_snapshot VALUES (10), (20);
CREATE TABLE cap_budget_snapshot(k integer);
INSERT INTO cap_budget_snapshot VALUES (10), (20);
CREATE TABLE cap_constraint_history(k integer, label text);
INSERT INTO cap_constraint_history VALUES (1, 'old row'), (2, 'new');
ALTER TABLE cap_constraint_history ADD CONSTRAINT octet_bound CHECK (octet_length(label) <= 4) NOT VALID;
CREATE INDEX ON cap_left (k);
CREATE SEQUENCE cap_sequence;
CREATE ROLE cap_view_owner;
CREATE ROLE cap_cursor_reader;
GRANT SELECT ON cap_left TO cap_view_owner;
CREATE VIEW cap_owner_view AS SELECT k FROM cap_left;
ALTER VIEW cap_owner_view OWNER TO cap_view_owner;
CREATE DOMAIN cap_domain AS integer CHECK (VALUE > 0);
CREATE TABLE cap_stream(k integer, label text STORAGE PLAIN CHECK (octet_length(label) <= 1400));
INSERT INTO cap_stream SELECT i, repeat('a', 1400) FROM generate_series(1, 8300) AS i;
CREATE TABLE cap_compressed_copy(value text COMPRESSION pglz);
INSERT INTO cap_compressed_copy VALUES (repeat('a', 60000));
CREATE TABLE cap_plain_copy(value text STORAGE PLAIN);
INSERT INTO cap_plain_copy SELECT value FROM cap_compressed_copy;
CREATE TABLE cap_toasted(k integer, label varchar(8192) STORAGE EXTERNAL COLLATE "C",
                         unbounded text STORAGE EXTERNAL,
                         bounded text STORAGE EXTERNAL CHECK (octet_length(bounded) <= 16000));
INSERT INTO cap_toasted VALUES (1, repeat('é', 3500), repeat('𐐀', 3500), repeat('𐐀', 3500)),
                              (2, NULL, NULL, NULL);
CREATE TABLE cap_json(k integer, value json CHECK (octet_length(value::text) <= 12000));
INSERT INTO cap_json VALUES (1, (repeat(' ', 9000) || '{ "x": 1, "x": 2 }')::json), (2, NULL);
CREATE TABLE cap_json_normalized(value json CHECK (octet_length((value::jsonb)::text) <= 32));
INSERT INTO cap_json_normalized SELECT value FROM cap_json;
CREATE TABLE cap_bounded_types(
    k integer, amount numeric(38,38) CHECK (amount <> 'NaN'::numeric),
    stamp timestamp(4) CHECK (stamp >= timestamp '1900-01-01' AND stamp < timestamp '2100-01-01'),
    instant timestamptz(6) CHECK (instant >= timestamptz '1900-01-01 00:00:00+00')
        CHECK (instant < timestamptz '2100-01-01 00:00:00+00'),
    uid uuid, day date, clock time(3));
INSERT INTO cap_bounded_types VALUES
    (1, '-0.99999999999999999999999999999999999999', '2024-11-03 01:30:00.1234',
     '2024-11-03 01:30:00.123456-04', '63ad5352-c84b-47f8-bdf7-cea2e77ab181', '-infinity', '24:00:00'),
    (2, '0.00000000000000000000000000000000000001', '2024-11-03 01:30:00.4321',
     '2024-11-03 01:30:00.123456-05', '72948e9e-ec46-4e60-8037-46f935e34068', '4714-11-24 BC', '23:59:59.123'),
    (3, NULL, NULL, NULL, NULL, NULL, NULL);
CREATE TABLE cap_unproved_types(
    keep boolean, amount numeric(10,2) CHECK (amount <> 'NaN'::numeric OR keep),
    instant timestamptz CHECK (instant >= timestamptz '1900-01-01 00:00:00+00'));
INSERT INTO cap_unproved_types VALUES (true, 'NaN', '294270-01-01 00:00:00+00');
CREATE TABLE cap_capacity_input(a integer, b integer, c integer, d integer);
INSERT INTO cap_capacity_input SELECT i, i * 2, i * 3, i * 4 FROM generate_series(1, 150000) AS i;
-- The analyst may read this table, but has no USAGE on its schema, as through a SECURITY INVOKER view.
CREATE SCHEMA qi_private;
CREATE TABLE qi_private.secret(k integer);
INSERT INTO qi_private.secret SELECT i FROM generate_series(1, 10) AS i;
CREATE VIEW cap_invoker_view WITH (security_invoker = true) AS SELECT k FROM qi_private.secret;
GRANT SELECT ON qi_private.secret, cap_invoker_view TO qi_analyst;
ALTER ROLE qi_analyst SET pg_qi.routing_mode = 'qualified';
-- Sixteen integer columns, whose stream needs more working memory than a small DuckDB limit leaves.
CREATE TABLE cap_wide_stream AS SELECT i AS c1, i + 1 AS c2, i + 2 AS c3, i + 3 AS c4, i + 4 AS c5, i + 5 AS c6,
    i + 6 AS c7, i + 7 AS c8, i + 8 AS c9, i + 9 AS c10, i + 10 AS c11, i + 11 AS c12, i + 12 AS c13, i + 13 AS c14,
    i + 14 AS c15, i + 15 AS c16 FROM generate_series(1, 8300) AS i;
-- A SQL function whose query is planned with a carrier in a read-only transaction, and a probe of how much memory
-- the backend holds after many calls of it in one transaction.
CREATE FUNCTION cap_lookup(integer) RETURNS integer STABLE LANGUAGE sql AS 'SELECT k FROM cap_left WHERE k = $1';
CREATE FUNCTION cap_memory_growth(calls integer) RETURNS bigint STABLE LANGUAGE plpgsql AS $$
DECLARE
    v integer;
    before bigint;
    after bigint;
BEGIN
    FOR i IN 1..100 LOOP v := cap_lookup(i % 4 + 1); END LOOP;
    SELECT sum(total_bytes) INTO before FROM pg_backend_memory_contexts;
    FOR i IN 1..calls LOOP v := cap_lookup(i % 4 + 1); END LOOP;
    SELECT sum(total_bytes) INTO after FROM pg_backend_memory_contexts;
    RETURN after - before;
END $$;
-- SECURITY DEFINER functions of another role: one fails, and one reads a cursor that the caller declared.
CREATE FUNCTION qi_definer_fail() RETURNS integer LANGUAGE plpgsql SECURITY DEFINER AS $$BEGIN RETURN 1 / 0; END $$;
CREATE FUNCTION qi_definer_fetch(c refcursor) RETURNS integer LANGUAGE plpgsql SECURITY DEFINER AS $$
DECLARE r integer;
BEGIN FETCH c INTO r; RETURN r; END $$;
ALTER FUNCTION qi_definer_fail() OWNER TO qi_definer_owner;
ALTER FUNCTION qi_definer_fetch(refcursor) OWNER TO qi_definer_owner;
-- A domain whose check runs that function while Bind reads a parameter, with no executor active.
CREATE DOMAIN qi_fetch_on_input AS refcursor CHECK (qi_definer_fetch(VALUE) IS NOT NULL);
CREATE TABLE cap_spill_left(a integer);
INSERT INTO cap_spill_left SELECT i FROM generate_series(1, 1000000) AS i;
CREATE TABLE cap_spill_right(b integer);
INSERT INTO cap_spill_right SELECT 1000001 - i FROM generate_series(1, 1000000) AS i;
-- Four million rows, so that a scan whose pushed qual rejects every row runs long enough for repeated
-- interrupt requests.
CREATE TABLE cap_signal(k integer);
INSERT INTO cap_signal SELECT i FROM generate_series(1, 4000000) AS i;
-- The varchar(150) acceptance case: a bounded varchar column that the client sees with typmod 154, compared
-- under the bytewise C collation. Row 3 is 150 two-byte characters, row 4 NULL and row 5 empty.
CREATE TABLE cap_varchar150(k integer, v varchar(150) COLLATE "C");
INSERT INTO cap_varchar150 VALUES (1, 'a'), (2, repeat('x', 150)), (3, repeat('ž', 150)), (4, NULL), (5, ''),
    (6, 'žluťoučký kůň');
-- A heap table whose plans the lifecycle check invalidates through DDL, privileges and row security.
CREATE TABLE cap_lifecycle(k integer, v integer);
INSERT INTO cap_lifecycle SELECT i, i % 97 FROM generate_series(1, 10000) AS i;
CREATE TABLE cap_rls(k integer);
INSERT INTO cap_rls VALUES (2), (5);
ALTER TABLE cap_rls ENABLE ROW LEVEL SECURITY;
INSERT INTO cap_left VALUES
  (1, 10, 'one'), (2, 20, 'é'), (3, 30, 'three'), (4, 40, '𐐀'), (4, 40, NULL), (NULL, 50, 'null');
INSERT INTO cap_right VALUES (1, 4), (2, 0), (2, 8), (4, 3), (4, NULL), (5, 11), (NULL, 9);
CREATE TABLE cap_twin (LIKE cap_left INCLUDING ALL);
INSERT INTO cap_twin SELECT * FROM cap_left;
-- Stored values that only C code or damage produce: text that is not valid UTF-8, and damaged compressed data.
CREATE FUNCTION cap_invalid_text() RETURNS text AS :'lab', 'qi_select_test_invalid_text' LANGUAGE C STRICT;
CREATE FUNCTION cap_damaged_compressed() RETURNS text AS :'lab', 'qi_select_test_damaged_compressed'
  LANGUAGE C STRICT;
CREATE TABLE cap_damaged_text(k integer, label text STORAGE PLAIN CHECK (octet_length(label) <= 64));
INSERT INTO cap_damaged_text VALUES (1, 'one'), (2, cap_invalid_text()), (3, 'three');
CREATE TABLE cap_damaged_toast(k integer, body text CHECK (octet_length(body) <= 64));
INSERT INTO cap_damaged_toast VALUES (1, 'one'), (2, cap_damaged_compressed()), (3, 'three');
-- DuckDB could push the comparison of body into its scan, but the native plan evaluates k <> j first.
CREATE TABLE cap_damaged_pushed(k integer, j integer, body text COLLATE "C" CHECK (octet_length(body) <= 64));
INSERT INTO cap_damaged_pushed VALUES (1, 0, 'one'), (2, 2, cap_damaged_compressed()), (3, 0, 'three');
-- PLAIN storage keeps an inline compressed value as it is given.
CREATE TABLE cap_damaged_plain(k integer, j integer,
                               body text STORAGE PLAIN COLLATE "C" CHECK (octet_length(body) <= 64));
INSERT INTO cap_damaged_plain VALUES (1, 0, 'one'), (2, 2, cap_damaged_compressed()), (3, 0, 'three');
-- Only row 2 is stored out of line, all of it in block 0 of the TOAST relation, which is damaged below.
CREATE TABLE cap_damaged_external(k integer, body text STORAGE EXTERNAL CHECK (octet_length(body) <= 100000));
INSERT INTO cap_damaged_external VALUES (1, 'one'), (2, repeat('x', 5000)), (3, 'three');
CREATE TABLE cap_empty(k integer);
-- A linguistic libc collation and C.UTF-8, which the provider does not prove bytewise.
DO $$
DECLARE
    linguistic name;
    c_utf8 name;
BEGIN
    SELECT collname INTO linguistic FROM pg_collation
     WHERE collprovider = 'c' AND collencoding = pg_char_to_encoding('UTF8')
       AND collcollate NOT IN ('C', 'POSIX') AND collcollate NOT ILIKE 'C.%'
     ORDER BY collname LIMIT 1;
    SELECT collname INTO c_utf8 FROM pg_collation
     WHERE collprovider = 'c' AND collencoding = pg_char_to_encoding('UTF8') AND collcollate ILIKE 'C.utf%8'
     ORDER BY collname LIMIT 1;
    IF linguistic IS NULL OR c_utf8 IS NULL THEN
        RAISE EXCEPTION 'the qualified suite needs a linguistic and a C.UTF-8 libc collation';
    END IF;
    EXECUTE format('CREATE TABLE cap_linguistic(k integer, label varchar(32) STORAGE PLAIN COLLATE %I, '
                   'code varchar(32) STORAGE PLAIN COLLATE %I)', linguistic, c_utf8);
END
$$;
INSERT INTO cap_linguistic SELECT k, label, label FROM cap_left;
CREATE FUNCTION cap_fetch(p refcursor) RETURNS integer LANGUAGE plpgsql AS $$
DECLARE result integer;
BEGIN
  FETCH p INTO result;
  RETURN result;
END
$$;
CREATE FUNCTION cap_volatile(i integer) RETURNS integer VOLATILE LANGUAGE plpgsql
  AS $$ BEGIN RETURN i; END $$;
CREATE FUNCTION cap_volatile_step(state integer, value integer) RETURNS integer VOLATILE LANGUAGE sql
  AS 'SELECT coalesce(state, 0) + coalesce(value, 0)';
CREATE AGGREGATE cap_volatile_sum(integer) (SFUNC = cap_volatile_step, STYPE = integer);
CREATE DOMAIN cap_volatile_domain AS integer CHECK (cap_volatile(VALUE) > 0);
CREATE FUNCTION cap_nested() RETURNS bigint STABLE LANGUAGE plpgsql AS $$
DECLARE result bigint;
BEGIN
  SELECT count(*) INTO result FROM cap_left;
  RETURN result;
END
$$;
CREATE FUNCTION cap_nested_snapshot() RETURNS bigint STABLE LANGUAGE plpgsql AS $$
DECLARE result bigint;
BEGIN
  SELECT count(*) INTO result FROM cap_snapshot;
  RETURN result;
END
$$;
CREATE FUNCTION cap_no_carrier() RETURNS integer STABLE LANGUAGE plpgsql AS $$
DECLARE result integer;
BEGIN
  SELECT 7 INTO result WHERE true;
  RETURN result;
END
$$;
CREATE FUNCTION cap_nested_values() RETURNS integer STABLE LANGUAGE plpgsql AS $$
DECLARE value integer;
DECLARE answer integer := 0;
BEGIN
  FOR value IN SELECT a FROM (VALUES (10, 3), (20, 1), (30, 2)) AS v(a,b) ORDER BY b LOOP
    answer := answer * 100 + value;
  END LOOP;
  RETURN answer;
END
$$;
CREATE OPERATOR public.=== (PROCEDURE = pg_catalog.int4eq, LEFTARG = integer, RIGHTARG = integer);
-- A set-returning SQL function in a target list runs value-per-call: its query runs again at each call.
CREATE FUNCTION cap_values_srf() RETURNS SETOF integer STABLE LANGUAGE sql
  AS 'SELECT a FROM (VALUES (10, 3), (20, 1), (30, 2)) AS v(a, b) ORDER BY b';
ANALYZE comparison_heap;
ANALYZE cap_left;
ANALYZE cap_right;
ANALYZE cap_twin;
ANALYZE cap_linguistic;
ANALYZE cap_empty;
ANALYZE cap_spill_left;
ANALYZE cap_spill_right;
ANALYZE cap_signal;
ANALYZE cap_varchar150;
ANALYZE cap_lifecycle;
ANALYZE cap_wide_stream;
ANALYZE qi_private.secret;
SQL
# Damage the page that holds row 2's out-of-line value while the server is stopped: its header claims a lower
# bound beyond its upper bound, so reading the page fails verification with XX001.
toast=$("$pgbin/psql" -XqAt -h "$output/socket" postgres -c CHECKPOINT \
    -c "SELECT pg_relation_filepath(reltoastrelid) FROM pg_class WHERE relname = 'cap_damaged_external'")
"$pgbin/pg_ctl" -D "$output/data" -m fast -w stop >>"$output/cleanup.log"
printf '\377\377' | dd of="$output/data/$toast" bs=1 seek=12 count=2 conv=notrunc status=none
start_main
python3 "$site/qualified_budget.py" "$output/socket" --output "$output/budget-evidence.json" \
    --pairs "${QI_SELECT_BUDGET_BENCHMARK_PAIRS:-0}" | tee "$output/budget.txt"
feedback_options=()
if [[ ${QI_SELECT_FEEDBACK_EXTENDED:-0} == 1 ]]; then
    feedback_options+=(--extended)
fi
python3 "$site/qualified_feedback.py" "$output/socket" --output "$output/feedback-evidence.json" \
    "${feedback_options[@]}" | tee "$output/feedback.txt"
python3 "$site/qualified_protocol.py" "$output/socket" | tee "$output/protocol.txt"
python3 "$site/qualified_capabilities.py" "$output/socket" | tee "$output/capabilities.txt"
python3 - "$output/postmaster.log" <<'PY'
import sys
from pathlib import Path

lines = Path(sys.argv[1]).read_text().splitlines()
assert any("pg_qi SELECT failed stage=start sqlstate=XX001" in line for line in lines)
assert any("pg_qi nested SELECT failed stage=run sqlstate=22012" in line for line in lines)
selected = "engine=duckdb reason=selected proposals=1 scans=1"
unobserved = "engine=postgresql reason=capture proposals=0 scans=0"
for function, expected in (("cap_nested", [selected]), ("cap_nested_snapshot", [selected, selected]),
                           ("cap_no_carrier", [unobserved]), ("inline_code_block", [selected])):
    decisions = [line.split("pg_qi nested SELECT ", 1)[1] for i, line in enumerate(lines[:-2])
                 if "pg_qi nested SELECT " in line and f"PL/pgSQL function {function}" in lines[i + 2]
                 and " failed " not in line
                 and (function != "inline_code_block" or "SELECT count(*)" in lines[i + 1])
                 and (function == "inline_code_block" or f"{function}()" in lines[i + 2])]
    assert decisions == expected, (function, decisions)

# Statements that functions run while the client's statement is bound,
# planned or copied are nested, even at executor depth zero.
traced = []
for i, line in enumerate(lines):
    marker = line.find("DEBUG:  pg_qi ")
    if marker < 0 or " SELECT " not in line[marker:] or " SELECT proposal " in line:
        continue
    context = []
    j = i + 1
    if j < len(lines) and "CONTEXT:  " in lines[j]:
        context.append(lines[j].split("CONTEXT:  ", 1)[1])
        j += 1
        while j < len(lines) and lines[j].startswith("\t"):
            context.append(lines[j].strip())
            j += 1
    traced.append((line[marker:].startswith("DEBUG:  pg_qi nested SELECT "), " | ".join(context), line))
for function in ("utility_default", "utility_argument", "utility_twin_check"):
    seen = [(nested, line) for nested, context, line in traced if f"{function}" in context]
    assert seen and all(nested for nested, _ in seen), (function, seen)

# Each closed provider stream reports DuckDB's buffered peak within the declared bytes.
streams = [line.split("pg_duckdb local stream buffered ", 1)[1] for line in lines
           if "pg_duckdb local stream buffered " in line]
assert streams, "no streaming read reported its buffer"
for stream in streams:
    peak, declared = (int(field.split("=", 1)[1]) for field in stream.split())
    assert 0 < declared and peak <= declared, stream
assert not any("WARNING:  pg_duckdb local stream" in line for line in lines)
print("Nested routing audit identifies each user statement and omits provider-internal scans")
PY
PYTHONPATH="$site/../../..${PYTHONPATH:+:$PYTHONPATH}" python3 "$site/qualified_diagnostics.py" "$output/socket" "$output/diagnostics" \
    --pairs "${QI_SELECT_DIAGNOSTIC_PAIRS:-1}" --noop-pairs "${QI_SELECT_DIAGNOSTIC_NOOP_PAIRS:-2}" | tee "$output/diagnostics.txt"
# auto_explain loaded before pg_qi and logging every statement. A delegated materialisation runs DuckDB's PostgreSQL
# scan inside pg_qi's ExecutorRun hook, before auto_explain's, so auto_explain logs that scan as a top-level
# statement, and its ExecutorEnd reads the scan's query text.
"$pgbin/pg_ctl" -D "$output/data" -m fast -w stop >>"$output/cleanup.log"
(ulimit -v "$address_limit_kb" && "$pgbin/pg_ctl" -D "$output/data" -l "$output/explained.log" -w start \
    -o "-k $output/socket -c listen_addresses= -c max_connections=2 -c superuser_reserved_connections=0 -c shared_preload_libraries=auto_explain,pg_duckdb,$output/pg_qi_select_site_lab,pg_qi -c auto_explain.log_min_duration=0 -c qi_select_test.address_baseline_mb=$baseline_mb -c duckdb.enable_external_access=off -c duckdb.autoinstall_known_extensions=off -c duckdb.autoload_known_extensions=off -c duckdb.threads=1 -c duckdb.async_threads=0 -c duckdb.max_memory=768 -c duckdb.max_workers_per_postgres_scan=0 -c duckdb.max_temp_directory_size=512MB -c duckdb.postgres_role=qi_duckdb_users")
"$pgbin/psql" -XqAt -h "$output/socket" -v ON_ERROR_STOP=1 postgres >"$output/explained.txt" <<'SQL'
SET default_transaction_read_only = on;
SET pg_qi.routing_mode = qualified;
SELECT count(*) FROM cap_left WHERE k >= 2;
SHOW pg_qi.qualified_evidence;
SET default_transaction_read_only = off;
SELECT k FROM cap_left WHERE k = 1 FOR SHARE;
SHOW pg_qi.qualified_evidence;
SQL
python3 - "$output/explained.txt" "$output/explained.log" <<'PY'
import sys
from pathlib import Path

count, audit, locked_key, native = Path(sys.argv[1]).read_text().splitlines()
facts = dict(field.split("=", 1) for field in audit.split(";"))
assert count == "4" and (facts["engine"], facts["delivery"], facts["provider_scans"]) == (
    "duckdb", "materialized", "1"), (count, facts)
assert locked_key == "1" and native == "not_observed;reason=side_effects;engine=postgresql", (locked_key, native)
texts = [line.split("Query Text: ", 1)[1] for line in Path(sys.argv[2]).read_text().splitlines()
         if "Query Text: " in line]
client_queries = {"SELECT count(*) FROM cap_left WHERE k >= 2;", "SELECT k FROM cap_left WHERE k = 1 FOR SHARE;"}
scans = [text for text in texts if text not in client_queries and "cap_left" in text]
assert scans and all(text.isprintable() and text.startswith("SELECT ") for text in scans), texts
print("auto_explain logs DuckDB's scan of a delegated read with its query text")
PY

"$pgbin/pg_ctl" -D "$output/data" -m fast -w stop >>"$output/cleanup.log"
(ulimit -v "$address_limit_kb" && "$pgbin/pg_ctl" -D "$output/data" -l "$output/standalone.log" -w start \
    -o "-k $output/socket -c listen_addresses= -c max_connections=1 -c superuser_reserved_connections=0 -c shared_preload_libraries=$output/pg_qi_select_site_lab,pg_qi -c qi_select_test.address_baseline_mb=$baseline_mb")
"$pgbin/psql" -XqAt -h "$output/socket" -v ON_ERROR_STOP=1 postgres >"$output/standalone.txt" <<'SQL'
CREATE EXTENSION pg_qi;
SELECT current_setting('duckdb.force_execution', true) IS NULL;
SET default_transaction_read_only = on;
SET work_mem = '4MB';
SET pg_qi.routing_mode = qualified;
SET qi_select_test.alternate_provider = on;
SELECT 42;
SHOW pg_qi.qualified_evidence;
SQL
python3 - "$output/standalone.txt" <<'PY'
import sys
from pathlib import Path

absent, value, audit = Path(sys.argv[1]).read_text().splitlines()
facts = dict(field.split("=", 1) for field in audit.split(";"))
assert absent == "t" and value == "42" and facts["engine"] == "postgresql", (absent, value, facts)
assert facts["reason"] == "plan" and facts["proposals"] == "1", facts
print("A separately registered provider was consulted without pg_duckdb loaded")
PY
python3 "$site/qualified_portals.py" "$output/socket" | tee "$output/portals.txt"
# The postmaster dies while a delegated stream's scan call waits for I/O inside DuckDB. The backend must exit as a
# native read does, and the server must start again afterwards.
"$pgbin/pg_ctl" -D "$output/data" -m fast -w stop >>"$output/cleanup.log"
start_main
python3 "$site/qualified_exit.py" "$output/socket" "$output/data" | tee "$output/exit.txt"
start_main
"$pgbin/psql" -XqAt -h "$output/socket" -c "SELECT 'the server started again'" postgres | tee -a "$output/exit.txt"
