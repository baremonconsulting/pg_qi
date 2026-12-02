#!/usr/bin/env bash
set -euo pipefail

major=${1:?PostgreSQL major version is required}
pgbin=${PG_INSTALL_ROOT:-/usr/lib/postgresql}/$major/bin
repo=$(cd "$(dirname "$0")/../.." && pwd)
output=$(mktemp)
trap 'rm -f "$output"' EXIT

"$pgbin/psql" -XqAt -v ON_ERROR_STOP=1 postgres >"$output" <<'SQL'
DROP TABLE IF EXISTS select_shadow_fact, select_shadow_group;
CREATE TABLE select_shadow_group(id integer PRIMARY KEY, label varchar(32) NOT NULL);
CREATE TABLE select_shadow_fact(id bigint PRIMARY KEY, gid integer, score integer);
ALTER TABLE select_shadow_fact ADD COLUMN guid uuid, ADD COLUMN message json,
    ADD COLUMN amount numeric(8,4), ADD COLUMN instant timestamptz;
INSERT INTO select_shadow_group VALUES (1, 'alpha'), (2, 'beta');
INSERT INTO select_shadow_fact VALUES (11, 1, 2), (12, 1, 3), (13, 2, 1);

SET pg_qi.routing_mode = shadow;
SET plan_cache_mode = force_custom_plan;
SELECT g.label, count(DISTINCT f.id)
FROM select_shadow_fact f LEFT JOIN select_shadow_group g ON g.id = f.gid
WHERE f.score >= 2 GROUP BY g.label;
SHOW pg_qi.decision_snapshot;
SHOW pg_qi.select_evidence;

SELECT g.label, count(DISTINCT f.id)
FROM select_shadow_fact f LEFT JOIN select_shadow_group g ON g.id = f.gid
WHERE f.score >= $1 AND g.label = $2 GROUP BY g.label
\bind 2 alpha
\g
SHOW pg_qi.decision_snapshot;
SHOW pg_qi.select_evidence;

SET plan_cache_mode = force_generic_plan;
PREPARE select_shadow_generic(bigint) AS SELECT gid FROM select_shadow_fact WHERE id = $1;
EXECUTE select_shadow_generic(11);
SHOW pg_qi.decision_snapshot;
SHOW pg_qi.select_evidence;
EXECUTE select_shadow_generic(12);
SHOW pg_qi.decision_snapshot;
SHOW pg_qi.select_evidence;

SELECT gid FROM select_shadow_fact WHERE id = $1
\bind 11
\g
SHOW pg_qi.decision_snapshot;
SHOW pg_qi.select_evidence;

SELECT gid FROM select_shadow_fact WHERE id = 11
\bind
\g
SHOW pg_qi.decision_snapshot;
SHOW pg_qi.select_evidence;

SELECT id FROM select_shadow_fact WHERE id = 11 FOR UPDATE;
SHOW pg_qi.decision_snapshot;
SHOW pg_qi.select_evidence;

SELECT id, random() IS NOT NULL FROM select_shadow_fact WHERE id = 11;
SHOW pg_qi.decision_snapshot;
SHOW pg_qi.select_evidence;

ALTER TABLE select_shadow_fact ENABLE ROW LEVEL SECURITY;
SELECT id FROM select_shadow_fact WHERE id = 11;
SHOW pg_qi.decision_snapshot;
SHOW pg_qi.select_evidence;
ALTER TABLE select_shadow_fact DISABLE ROW LEVEL SECURITY;

SELECT id::numeric FROM select_shadow_fact WHERE id = 11;
SHOW pg_qi.decision_snapshot;
SHOW pg_qi.select_evidence;

SELECT guid, message, amount, instant FROM select_shadow_fact WHERE id = 11;
SHOW pg_qi.decision_snapshot;
SHOW pg_qi.select_evidence;

BEGIN;
SELECT id FROM select_shadow_fact WHERE id = 11;
SHOW pg_qi.decision_snapshot;
SHOW pg_qi.select_evidence;
COMMIT;

CREATE ROLE select_shadow_guest;
GRANT SELECT ON select_shadow_fact TO select_shadow_guest;
SET ROLE select_shadow_guest;
SELECT id FROM select_shadow_fact WHERE id = 11;
SHOW pg_qi.select_evidence;
RESET ROLE;
DROP OWNED BY select_shadow_guest;
DROP ROLE select_shadow_guest;

SET pg_qi.routing_mode = qualified;
SELECT id FROM select_shadow_fact WHERE id = 11;
SHOW pg_qi.qualified_evidence;

SET pg_qi.routing_mode = off;
SELECT id FROM select_shadow_fact WHERE id = 11;
SHOW pg_qi.decision_snapshot;
SHOW pg_qi.select_evidence;
DROP TABLE select_shadow_fact, select_shadow_group;
SQL

python3 - "$repo" "$output" <<'PY'
import os
import sys
from pathlib import Path

repo, output = map(Path, sys.argv[1:])
sys.path.insert(0, str(repo / "tools/phase7"))
from decision_snapshot import parse_v3

lines = output.read_text().splitlines()
decisions = [parse_v3(line) for line in lines if line.startswith("v=3;")]
facts = [dict(field.split("=", 1) for field in line.split(";"))
         for line in lines if line.startswith("v=1;s=complete;")]
expected = [
    ("preflight_passed", "simple", "unknown", "unknown", "unknown"),
    ("preflight_passed", "custom_bind", "unknown", "unknown", "unknown"),
    ("unbound_parameter", "sql_execute", "unknown", "not_evaluated", "not_evaluated"),
    ("unbound_parameter", "sql_execute", "unknown", "not_evaluated", "not_evaluated"),
    ("unbound_parameter", "generic_bind", "unknown", "not_evaluated", "not_evaluated"),
    ("preflight_passed", "parameterless_bind", "unknown", "unknown", "unknown"),
    ("side_effects", "simple", "unknown", "veto", "not_evaluated"),
    ("side_effects", "simple", "unknown", "veto", "not_evaluated"),
    ("security_context", "simple", "unknown", "veto", "not_evaluated"),
    ("preflight_passed", "simple", "unknown", "unknown", "unknown"),
    ("preflight_passed", "simple", "unknown", "unknown", "unknown"),
    ("preflight_passed", "simple", "unknown", "unknown", "unknown"),
]

assert len(facts) == len(expected) and len(decisions) == len(expected) + 1, lines
for fact, decision, (reason, origin, eligible, safe, beneficial) in zip(facts, decisions, expected):
    assert (fact["preflight"], fact["origin"], fact["exec_snapshot"]) == (reason, origin, "on"), fact
    for key in ("cid", "g", "e"):
        assert fact[key] == decision[key], (fact, decision)
    assert (decision["select.eligible"], decision["select.safe"], decision["select.beneficial"]) == (
        eligible, safe, beneficial), decision
    assert decision["mode"] == "shadow" and decision["barrier"] == "closed", decision
    assert decision["policy"] == "pass_through" and decision["force"] == "off", decision
    if reason == "preflight_passed":
        assert float(fact["total_cost"]) >= float(fact["startup_cost"]) >= 0, fact
        assert float(fact["rows"]) >= 0 and int(fact["width"]) >= 0, fact
    else:
        assert all(fact[key] == "unknown" for key in
                   ("startup_cost", "total_cost", "rows", "width")), fact

assert len([line for line in lines if line == "alpha|2"]) == 2, lines
assert facts[0]["literals"] == "1" and facts[0]["binds"] == "0", facts[0]
assert facts[1]["literals"] == "0" and facts[1]["binds"] == "2", facts[1]
assert facts[0]["exact_plan"] == "on" and facts[1]["exact_plan"] == "off", facts[:2]
assert facts[0]["relations"] == facts[1]["relations"] == "2", facts[:2]
assert facts[1]["root"] == facts[0]["root"] == "agg", facts[:2]
type_fact = facts[-2]
assert type_fact["type_uses"] == "6", type_fact
if os.getenv("PG_QI_EXPECT_LOCAL_TYPES") == "1":
    assert int(type_fact["transport_revision"]) > 0, type_fact
if int(type_fact["transport_revision"]) > 0:
    # UUID, JSON, integer comparison inputs. Stored numeric and timestamptz
    # need proof of a narrower domain than their declared catalogue types.
    assert type_fact["type_rules"] == "4", type_fact
else:
    assert type_fact["type_rules"] == "0", type_fact
assert facts[0]["in_block"] == "off" and facts[-1]["in_block"] == "on", facts
assert decisions[2]["e"] == decisions[3]["e"], decisions
assert "v=1;s=denied" in lines and "v=1;s=none" in lines, lines
qualified = [line for line in lines if line.startswith(("not_observed;", "sequence="))]
assert len(qualified) == 1, qualified
if qualified[0].startswith("not_observed;"):
    assert qualified[0] == "not_observed;reason=provider;engine=postgresql", qualified
else:
    receipt = dict(field.split("=", 1) for field in qualified[0].split(";"))
    assert (receipt["engine"], receipt["reason"], receipt["provider_scans"],
            receipt["proposals"]) == ("postgresql", "calibration", "0", "0"), receipt
assert decisions[-1]["mode"] == "off" and decisions[-1]["select.eligible"] == "not_evaluated", decisions
PY
