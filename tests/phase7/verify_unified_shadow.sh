#!/usr/bin/env bash
set -euo pipefail

pg_config=${PG_CONFIG:-pg_config}
psql=$("$pg_config" --bindir)/psql
repo=$(cd "$(dirname "$0")/../.." && pwd)
outer_hook=${PG_QI_OUTER_HOOK_LIBRARY:-"\$libdir/pg_qi_outer_test"}
output=$(mktemp)
trap 'rm -f "$output"' EXIT

"$psql" -XqAt -v ON_ERROR_STOP=1 -v "outer_hook=$outer_hook" \
    "${PGDATABASE:-postgres}" >"$output" <<'SQL'
SELECT 'unified_shadow_' || pg_backend_pid() AS test_schema \gset
CREATE SCHEMA :"test_schema";
SET search_path TO :"test_schema", pg_catalog;
CREATE TABLE facts(k integer, v integer);
CREATE TABLE categories(k integer);
INSERT INTO facts VALUES (1, 10), (1, NULL), (2, 20);
INSERT INTO categories VALUES (1), (2);
ANALYZE facts;
ANALYZE categories;
CREATE FUNCTION reset_metrics() RETURNS void
AS :'outer_hook', 'pg_qi_outer_test_reset_metrics' LANGUAGE C;

SET duckdb.force_execution = off;
SET max_parallel_workers_per_gather = 0;
SET pg_qi.routing_mode = off;
\echo OFF_JOIN
SELECT c.k, sum(f.v) FROM categories c JOIN facts f USING (k) GROUP BY c.k ORDER BY c.k;
\echo OFF_COUNT
SELECT count(*) FROM facts;

SET pg_qi.routing_mode = shadow;
\o /dev/null
SELECT reset_metrics();
\o
\echo SHADOW_COUNT
SELECT count(*) FROM facts;
SHOW pg_qi_outer_test.planner_calls;
SHOW pg_qi_outer_test.force_at_entry;
SHOW duckdb.force_execution;
SHOW pg_qi.shadow_request_applied;
SHOW pg_qi.plan_features;
SHOW pg_qi.select_evidence;
\set ON_ERROR_STOP off
SHOW pg_qi.decision_snapshot;
\echo :SQLSTATE
\set ON_ERROR_STOP on

\o /dev/null
SELECT reset_metrics();
\o
\echo SHADOW_JOIN
SELECT c.k, sum(f.v) FROM categories c JOIN facts f USING (k) GROUP BY c.k ORDER BY c.k;
SHOW pg_qi_outer_test.planner_calls;
SHOW pg_qi_outer_test.force_at_entry;
SHOW duckdb.force_execution;
SHOW pg_qi.shadow_request_applied;
SHOW pg_qi.plan_features;
SHOW pg_qi.select_evidence;
\set ON_ERROR_STOP off
SHOW pg_qi.decision_snapshot;
\echo :SQLSTATE
\set ON_ERROR_STOP on

SET pg_qi.routing_mode = qualified;
\o /dev/null
SELECT reset_metrics();
\o
\echo QUALIFIED_REFUSAL
SELECT count(*) FROM facts;
SHOW pg_qi_outer_test.planner_calls;
SHOW pg_qi_outer_test.force_at_entry;
SHOW duckdb.force_execution;
SHOW pg_qi.shadow_request_applied;
SHOW pg_qi.qualified_evidence;
DROP SCHEMA :"test_schema" CASCADE;
SQL

PYTHONPATH="$repo/tools/phase7" python3 - "$output" <<'PY'
import sys
from pathlib import Path

from decision_snapshot import parse_v3

names = {"OFF_COUNT", "OFF_JOIN", "SHADOW_COUNT", "SHADOW_JOIN", "QUALIFIED_REFUSAL"}
cases = {}
for line in Path(sys.argv[1]).read_text().splitlines():
    if line in names:
        rows = cases.setdefault(line, [])
    else:
        rows.append(line)
assert cases.keys() == names, cases


def fields(record):
    return dict(item.split("=", 1) for item in record.split(";") if "=" in item)


failures = []
for suffix, row_count in (("COUNT", 1), ("JOIN", 2)):
    rows = cases[f"SHADOW_{suffix}"]
    assert rows[:row_count] == cases[f"OFF_{suffix}"], rows
    assert rows[row_count:row_count + 4] == ["1", "off", "off", "off"], rows
    plan = fields(rows[row_count + 4])
    select = fields(rows[row_count + 5])
    assert select["preflight"] == "preflight_passed", select
    expected_plan = "bounded" if suffix == "COUNT" else "unknown"
    if plan.get("state") != expected_plan:
        failures.append(f"{suffix} P0 plan evidence was {plan}, expected {expected_plan}")
    if rows[-1] != "00000":
        failures.append(f"{suffix} composite snapshot returned SQLSTATE {rows[-1]}")
        continue

    snapshot = parse_v3(rows[-2])
    assert (snapshot["v"], snapshot["sv"], snapshot["s"]) == ("3", "3", "complete"), snapshot
    assert (snapshot["mode"], snapshot["policy"], snapshot["barrier"],
            snapshot["request_applied"]) == ("shadow", "pass_through", "closed", "off"), snapshot
    assert (snapshot["legacy_p0.present"], snapshot["legacy_p0.version"],
            snapshot["select.present"], snapshot["select.version"]) == ("on", "1", "on", "1"), snapshot
    assert "eligible" not in snapshot and "safe" not in snapshot and "beneficial" not in snapshot, snapshot
    assert all(plan[key] == select[key] == snapshot[key] for key in ("cid", "g", "e")), snapshot
    assert snapshot["select.preflight"] == select["preflight"], snapshot
    assert snapshot["select.state"] == "execution_attributed", snapshot
    if suffix == "COUNT":
        assert snapshot["legacy_p0.facts"] == "bounded", snapshot
        assert snapshot["legacy_p0.state"] == "execution_unproved", snapshot
        assert snapshot["legacy_p0.safe"] == "unknown", snapshot
    else:
        assert snapshot["legacy_p0.state"] == "rejected", snapshot
        assert snapshot["legacy_p0.eligible"] in {"unknown", "veto"}, snapshot
    assert snapshot["select.safe"] in {"unknown", "veto"}, snapshot

qualified = cases["QUALIFIED_REFUSAL"]
assert qualified[:1] == cases["OFF_COUNT"], qualified
assert qualified[1:5] == ["1", "off", "off", "off"], qualified
assert fields(qualified[5]).get("engine") == "postgresql", qualified
if failures:
    raise SystemExit("\n".join(failures))
print("unified shadow contract PASS")
PY
