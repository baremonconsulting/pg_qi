"""Independent, deterministic proofs of the private distribution fixtures."""

import argparse
from pathlib import Path


TABLES = {
    "reference": "comparison_heap",
    "equal": "comparison_equal",
    "low": "comparison_low",
    "skew": "comparison_skew",
    "null": "comparison_null",
}
KEYS = ("aa", "ab", "ac", "ad", "ae", "af", "ag")
RANGES = (62500, 58640, 31850, 51390, 59120, 51230, 63870)
ROW_COUNT = 2_100_000


def expected_value(distribution, position):
    if distribution == "low":
        return f"(id % {2 ** (position + 4)})::smallint"
    size = RANGES[position]
    canonical = (f"((hashint8(id * 8 + {position + 1})::bigint + 2147483648) "
                 f"% {size} - {size // 2})::smallint")
    if distribution in ("reference", "equal"):
        return canonical
    skewed = f"CASE WHEN id % 20 = 0 THEN {canonical} ELSE 0::smallint END"
    if distribution == "null" and position == 0:
        return f"CASE WHEN ((id - 1) / 20) % 4 = 0 THEN NULL ELSE {skewed} END"
    return skewed


def proof(distribution, table):
    """Compute every expected value from id, independently of the fixture loader."""
    predicates = "\n        AND ".join(
        f"{column} IS NOT DISTINCT FROM ({expected_value(distribution, position)})"
        for position, column in enumerate(KEYS)
    )
    return f"""-- Logical proof for {distribution} in the isolated reference schema.
SELECT count(*) = {ROW_COUNT} AND count(DISTINCT id) = {ROW_COUNT}
    AND min(id) = 1 AND max(id) = {ROW_COUNT}
    AND coalesce(bool_and(
        {predicates}
    ), false)
    AND (SELECT count(*) FROM pg_statistic WHERE starelid='public.{table}'::regclass
         AND NOT stainherit AND staattnum BETWEEN 1 AND 8) = 8
    AND (SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend') = 1
    AND NOT EXISTS (SELECT FROM pg_prepared_xacts)
    AND NOT pg_is_in_recovery()
    AND current_setting('autovacuum') = 'off'
    AND current_setting('wal_level') IN ('replica', 'logical')
FROM public.{table};
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("distribution", choices=TABLES)
    parser.add_argument("output", type=Path)
    parser.add_argument("--reloaded", action="store_true", help="prove the reloaded comparison_heap")
    args = parser.parse_args()
    table = TABLES["reference"] if args.reloaded else TABLES[args.distribution]
    with args.output.open("x") as stream:
        stream.write(proof(args.distribution, table))


if __name__ == "__main__":
    main()
