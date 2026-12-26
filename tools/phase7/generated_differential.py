#!/usr/bin/env python3
"""Seeded synthetic SELECT corpus for the existing three-arm differential oracle."""

from __future__ import annotations

from dataclasses import dataclass, replace
import random
import re
from typing import Callable


FIXED_SEEDS = (94, 20261218, 20261226)
WORKER_MODES = (2, 0)
MAX_SEED = 2**64 - 1


@dataclass(frozen=True)
class FixtureSize:
    left: int = 1024
    right: int = 256
    scan: int = 131072
    typed: int = 8

    def __post_init__(self):
        if not (1 <= self.left <= 65536 and 1 <= self.right <= 65536 and
                1 <= self.scan <= 1000000 and 1 <= self.typed <= 8):
            raise ValueError("fixture size outside the bounded synthetic corpus")


@dataclass(frozen=True)
class Case:
    name: str
    family: str
    sql: str
    ordered: bool
    bindings: tuple[tuple[int, str | None], ...] = ()


def generate_cases(seed: int) -> tuple[Case, ...]:
    if not 0 <= seed <= MAX_SEED:
        raise ValueError("seed must be an unsigned 64-bit integer")
    rng = random.Random(seed)
    start = rng.randint(1, 150)
    end = start + rng.randint(20, 70)
    interval = ((23, str(start)), (23, str(end)))
    limit = rng.choice((3, 5, 11, 19, 31))
    cases = [
        Case("boundary-values", "projection",
             "SELECT id, s16, v32, v64, flag, label, note FROM pq94_left "
             "WHERE id <= 8 ORDER BY id", True),
        Case("projection-bag", "projection",
             "SELECT bucket, flag, label, note FROM pq94_left WHERE id BETWEEN $1 AND $2",
             False, interval),
        Case("inner-join", "join",
             "SELECT l.bucket, l.v32, r.payload, r.flag FROM pq94_left l "
             "JOIN pq94_right r ON l.join_key = r.join_key WHERE l.id BETWEEN $1 AND $2",
             False, interval),
        Case("left-join", "join",
             "SELECT l.id AS left_id, r.id AS right_id, r.payload FROM pq94_left l "
             "LEFT JOIN pq94_right r ON l.join_key = r.join_key "
             "WHERE l.id BETWEEN $1 AND $2 ORDER BY l.id, r.id NULLS FIRST",
             True, interval),
        Case("aggregates", "aggregate",
             "SELECT count(*) AS row_count, count(s16) AS present_values, "
             "min(v32), max(v64), count(DISTINCT join_key) AS distinct_keys "
             "FROM pq94_left WHERE id BETWEEN $1 AND $2", True, interval),
        Case("group-distinct", "group_by",
             "SELECT bucket, count(*) AS row_count, count(DISTINCT join_key) AS distinct_keys, "
             "min(v32), max(v64) "
             "FROM pq94_left WHERE id >= $1 GROUP BY bucket ORDER BY bucket NULLS FIRST",
             True, ((23, str(start)),)),
        Case("group-unordered", "group_by",
             "SELECT flag, count(*) AS row_count, count(DISTINCT bucket) AS distinct_buckets FROM pq94_left "
             "WHERE id BETWEEN $1 AND $2 GROUP BY flag", False, interval),
        Case("distinct-values", "distinct",
             "SELECT DISTINCT bucket, flag, label FROM pq94_left WHERE id BETWEEN $1 AND $2",
             False, interval),
        # A unique final sort key makes the LIMIT independent of tie ordering.
        Case("ordered-limit", "order_limit",
             "SELECT id, v32, label FROM pq94_left "
             f"ORDER BY v32 DESC NULLS LAST, id LIMIT {limit}", True),
        Case("empty-range", "projection",
             "SELECT v32 FROM pq94_left WHERE id > $1 ORDER BY id",
             True, ((23, "2147483647"),)),
        Case("typed-int2", "typed", "SELECT id, s16 FROM pq94_left WHERE s16 >= $1 ORDER BY id",
             True, ((21, rng.choice(("-32768", "0", "32767"))),)),
        Case("typed-int4", "typed", "SELECT id, v32 FROM pq94_left WHERE v32 >= $1 ORDER BY id",
             True, ((23, rng.choice(("-2147483648", "0", "2147483647"))),)),
        Case("typed-int8", "typed", "SELECT id, v64 FROM pq94_left WHERE v64 >= $1 ORDER BY id",
             True, ((20, rng.choice(("-9223372036854775808", "0", "9223372036854775807"))),)),
        Case("typed-bool", "typed", "SELECT id, flag FROM pq94_left WHERE flag = $1 ORDER BY id",
             True, ((16, rng.choice(("true", "false"))),)),
        Case("typed-text", "typed", "SELECT id, note FROM pq94_left WHERE note = $1 ORDER BY id",
             True, ((25, rng.choice(("", "q'uote", "a\\b", "é"))),)),
        Case("typed-varchar", "typed", "SELECT id, label FROM pq94_left WHERE label = $1 ORDER BY id",
             True, ((1043, rng.choice(("", "a", "a ", "é", "𐐀"))),)),
        Case("typed-null", "typed",
             "SELECT id, $1::integer AS supplied FROM pq94_left "
             f"ORDER BY id LIMIT {limit}", True, ((23, None),)),
        # The existing row oracle compares integral, boolean and character
        # results. Exercise additional attested input types through typed
        # predicates with an integer result, without inventing new comparators.
        Case("typed-numeric", "typed",
             "SELECT id FROM pq94_typed WHERE amount >= $1 ORDER BY id",
             True, ((1700, rng.choice(("-999999999999.99", "0.00", "999999999999.99"))),)),
        Case("typed-date", "typed",
             "SELECT id FROM pq94_typed WHERE day >= $1 ORDER BY id",
             True, ((1082, rng.choice(("1900-01-01", "2024-02-29", "2099-12-31"))),)),
        Case("typed-time", "typed",
             "SELECT id FROM pq94_typed WHERE clock >= $1 ORDER BY id",
             True, ((1083, rng.choice(("00:00:00", "12:30:45.123", "23:59:59.999"))),)),
        Case("typed-timestamp", "typed",
             "SELECT id FROM pq94_typed WHERE stamp >= $1 ORDER BY id",
             True, ((1114, rng.choice(("1900-01-01 00:00:00", "2024-11-03 01:30:00.123",
                                      "2099-12-31 23:59:59.999"))),)),
        Case("typed-timestamptz", "typed",
             "SELECT id FROM pq94_typed WHERE instant >= $1 ORDER BY id",
             True, ((1184, rng.choice(("1900-01-01 00:00:00+00", "2024-11-03 01:30:00.123-04",
                                      "2099-12-31 23:59:59.999+00"))),)),
        Case("typed-uuid", "typed",
             "SELECT id FROM pq94_typed WHERE uid = $1 ORDER BY id",
             True, ((2950, rng.choice(("00000000-0000-0000-0000-000000000000",
                                       "63ad5352-c84b-47f8-bdf7-cea2e77ab181",
                                       "ffffffff-ffff-ffff-ffff-ffffffffffff"))),)),
        Case("typed-json", "typed",
             "SELECT id, doc::text AS document, $1::text AS supplied FROM pq94_typed ORDER BY id",
             True, ((114, rng.choice(('{ "a":1, "a":2 }', '[]', 'null'))),)),
        Case("parallel-scan", "parallel_scan",
             "SELECT bucket, count(*) AS row_count, count(DISTINCT item) AS distinct_items, min(id), max(id) "
             "FROM pq94_scan GROUP BY bucket ORDER BY bucket", True),
    ]
    return tuple(cases)


def fixture_sql(seed: int, size: FixtureSize = FixtureSize()) -> str:
    if not 0 <= seed <= MAX_SEED:
        raise ValueError("seed must be an unsigned 64-bit integer")
    offset = seed % 997
    typed_rows = [
        "(1, '-999999999999.99', '1900-01-01', '00:00:00', '1900-01-01 00:00:00', "
        "'1900-01-01 00:00:00+00', '00000000-0000-0000-0000-000000000000', '{\"a\":1}')",
        "(2, '0.00', '2024-02-29', '12:30:45.123', '2024-11-03 01:30:00.123', "
        "'2024-11-03 01:30:00.123-04', '63ad5352-c84b-47f8-bdf7-cea2e77ab181', '{\"a\":1,\"a\":2}')",
        "(3, '999999999999.99', '2099-12-31', '23:59:59.999', '2099-12-31 23:59:59.999', "
        "'2099-12-31 23:59:59.999+00', 'ffffffff-ffff-ffff-ffff-ffffffffffff', '[]')",
        "(4, NULL, NULL, NULL, NULL, NULL, NULL, NULL)",
        "(5, '0.01', '2024-02-29', '24:00:00', '2024-11-03 01:30:00.123', "
        "'2024-11-03 01:30:00.123-05', '63ad5352-c84b-47f8-bdf7-cea2e77ab181', '\"x\"')",
        "(6, '-0.01', '2000-02-29', '00:00:00', '2000-02-29 12:00:00', "
        "'2000-02-29 12:00:00+00', '00000000-0000-0000-0000-000000000001', 'null')",
        "(7, '0.00', '2024-02-29', '12:30:45.123', '2024-11-03 01:30:00.123', "
        "'2024-11-03 01:30:00.123-04', '63ad5352-c84b-47f8-bdf7-cea2e77ab181', '{\"a\":1}')",
        "(8, NULL, '2099-12-31', NULL, NULL, NULL, NULL, NULL)",
    ]
    values = ",\n".join(typed_rows[:size.typed])
    return f"""CREATE EXTENSION pg_duckdb;
CREATE TABLE pq94_left(
    id integer PRIMARY KEY,
    join_key integer,
    bucket integer,
    s16 smallint,
    v32 integer,
    v64 bigint,
    flag boolean,
    label varchar(32) COLLATE "C",
    note text COLLATE "C" CHECK (octet_length(note) <= 64)
) WITH (parallel_workers = 2);
INSERT INTO pq94_left
SELECT i,
    CASE WHEN i % 11 = 0 THEN NULL ELSE (i + {offset}) % 67 END,
    CASE WHEN i % 13 = 0 THEN NULL ELSE (i + {offset}) % 7 END,
    CASE i WHEN 1 THEN -32768 WHEN 2 THEN 32767 WHEN 3 THEN NULL
         ELSE ((i * 11 + {offset}) % 32767 - 16384) END::smallint,
    CASE i WHEN 1 THEN '-2147483648'::integer WHEN 2 THEN 2147483647
         WHEN 3 THEN NULL ELSE i * 19 - {offset} END,
    CASE i WHEN 1 THEN '-9223372036854775808'::bigint
         WHEN 2 THEN '9223372036854775807'::bigint WHEN 3 THEN NULL
         ELSE i::bigint * 1000000000 - {offset} END,
    CASE WHEN i % 7 = 0 THEN NULL ELSE i % 2 = 0 END,
    CASE i WHEN 1 THEN '' WHEN 2 THEN 'a' WHEN 3 THEN 'a '
         WHEN 4 THEN 'é' WHEN 5 THEN '𐐀' WHEN 6 THEN NULL
         ELSE 'tag-' || ((i + {offset}) % 9)::text END,
    CASE i WHEN 1 THEN '' WHEN 2 THEN 'q''uote' WHEN 3 THEN 'a' || chr(92) || 'b'
         WHEN 4 THEN 'é' WHEN 5 THEN NULL
         ELSE 'note-' || ((i + {offset}) % 5)::text END
FROM generate_series(1, {size.left}) AS i;
CREATE TABLE pq94_right(
    id integer PRIMARY KEY,
    join_key integer,
    payload text COLLATE "C" CHECK (octet_length(payload) <= 64),
    flag boolean
) WITH (parallel_workers = 2);
INSERT INTO pq94_right
SELECT i, CASE WHEN i % 17 = 0 THEN NULL ELSE (i + {offset}) % 43 END,
    CASE WHEN i % 9 = 0 THEN NULL ELSE 'payload-' || (i % 5)::text END,
    CASE WHEN i % 7 = 0 THEN NULL ELSE i % 2 = 0 END
FROM generate_series(1, {size.right}) AS i;
CREATE TABLE pq94_scan(id integer, bucket integer, item integer)
    WITH (parallel_workers = 2);
INSERT INTO pq94_scan
SELECT i, (i + {offset}) % 13, CASE WHEN i % 19 = 0 THEN NULL ELSE i % 1009 END
FROM generate_series(1, {size.scan}) AS i;
CREATE TABLE pq94_typed(
    id integer PRIMARY KEY,
    amount numeric(14,2) CHECK (amount <> 'NaN'::numeric),
    day date,
    clock time(3),
    stamp timestamp(3) CHECK (stamp >= timestamp '1900-01-01' AND stamp < timestamp '2100-01-01'),
    instant timestamptz(3) CHECK (instant >= timestamptz '1900-01-01 00:00:00+00'
                            AND instant < timestamptz '2100-01-01 00:00:00+00'),
    uid uuid,
    doc json CHECK (octet_length(doc::text) <= 64)
) WITH (parallel_workers = 2);
INSERT INTO pq94_typed VALUES
{values};
ANALYZE pq94_left;
ANALYZE pq94_right;
ANALYZE pq94_scan;
ANALYZE pq94_typed;
"""


def case_verdict(report: dict, workers: int, *, require_scan: bool = False) -> dict:
    """A positive generated SELECT cannot pass without all three proved arms."""
    verdict = report.get("result")
    if verdict != "PASS":
        return {"result": ("FAIL" if verdict == "ERROR_PARITY" else verdict
                           if verdict in {"FAIL", "INCONCLUSIVE", "INVALID"} else "INVALID"),
                "reason": "unexpected_error_parity" if verdict == "ERROR_PARITY"
                else report.get("reason", "missing_oracle_verdict")}
    comparisons = report.get("comparisons", [])
    if (report.get("reason") != "three_arm_equivalent" or len(comparisons) != 2 or
            {tuple(item.get("arms", [])) for item in comparisons if item.get("result") == "PASS"}
            != {("native", "forced"), ("native", "shadow")}):
        return {"result": "INCONCLUSIVE", "reason": "missing_oracle_comparisons"}
    evidence = report.get("execution_evidence", {})
    if set(evidence) != {"native", "forced", "shadow"}:
        return {"result": "INCONCLUSIVE", "reason": "missing_execution_evidence"}
    for arm, item in evidence.items():
        if (item.get("provider_workers") != workers or
                item.get("transaction_state") != {"before": "intrans", "after": "intrans",
                                                  "after_rollback": "idle"}):
            return {"result": "FAIL", "reason": "transaction_or_worker_mismatch"}
        scans = item.get("scan_workers")
        if not isinstance(scans, list) or any(type(n) is not int or n < 0 for n in scans):
            return {"result": "INCONCLUSIVE", "reason": "invalid_scan_evidence"}
        if (arm != "forced" and scans) or any(n > workers for n in scans):
            return {"result": "FAIL", "reason": "unexpected_provider_workers"}
    scans = evidence["forced"]["scan_workers"]
    if require_scan and (not scans or (workers > 0 and not any(scans))):
        return {"result": "INCONCLUSIVE", "reason": "requested_scan_mode_unproved"}
    return {"result": "PASS", "reason": "three_arm_equivalent"}


def failure_signature(result: dict) -> tuple:
    return result["result"], result["reason"], result.get("failure_context", {})


def reduction_fields(case: Case) -> tuple[str, ...]:
    return tuple(name for name in ("left", "right", "scan", "typed")
                 if re.search(rf"\bpq94_{name}\b", case.sql))


def reduce_fixture(initial: FixtureSize, failure: tuple,
                   replay: Callable[[FixtureSize], dict], *,
                   fields: tuple[str, ...] = ("left", "right", "scan", "typed"),
                   max_attempts: int = 16
                   ) -> tuple[FixtureSize, list[dict]]:
    """Keep only reductions reproducing the same confirmed failure."""
    if failure[0] != "FAIL":
        raise ValueError("only a proved failure can be reduced")
    current = initial
    attempts = []
    for field in fields:
        while getattr(current, field) > 1 and len(attempts) < max_attempts:
            candidate = replace(current, **{field: max(1, getattr(current, field) // 2)})
            result = replay(candidate)
            accepted = failure_signature(result) == failure
            attempts.append({"size": candidate.__dict__, "result": result,
                             "accepted": accepted})
            if not accepted:
                break
            current = candidate
    return current, attempts


class ParallelFinishWatch:
    """Track only consecutive samples of the same backend/query identity."""

    def __init__(self, threshold: float = 60, max_gap: float = 12):
        self.threshold = threshold
        self.max_gap = max_gap
        self.last = None
        self.first = {}
        self.reported = set()

    def forget(self, key: tuple[int, str, str]) -> None:
        self.first.pop(key, None)
        self.reported.discard(key)

    def observe(self, keys: set[tuple[int, str, str]], now: float
                ) -> list[tuple[int, str, str]]:
        if self.last is None or now - self.last > self.max_gap:
            self.first.clear()
            self.reported.clear()
        self.last = now
        self.first = {key: self.first.get(key, now) for key in keys}
        self.reported.intersection_update(keys)
        stuck = sorted(key for key, first in self.first.items()
                       if now - first >= self.threshold and key not in self.reported)
        self.reported.update(stuck)
        return stuck
