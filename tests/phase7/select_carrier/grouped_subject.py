"""The frozen PQ-98 grouped family, shared by functional and measured runs."""

KEYS = "abcdefg"
GROUPED_COLUMNS = ("bucket, count(*) AS row_count, count(amount) AS value_count, " +
                   ", ".join(f"count(a{key}) AS count_{key}, sum(a{key}) AS sum_{key}" for key in KEYS) +
                   ", sum(amount) AS total")
GROUPED_NAMES = ("bucket", "row_count", "value_count",
                 *(name for key in KEYS for name in (f"count_{key}", f"sum_{key}")), "total")
GROUPED_DESCRIPTOR = [(name.encode(), 21 if i == 0 else 20, -1, 0)
                      for i, name in enumerate(GROUPED_NAMES)]


def grouped_select(predicate):
    return (f"SELECT {GROUPED_COLUMNS} FROM grouped_heap WHERE id >= {predicate} "
            "GROUP BY bucket ORDER BY bucket ASC NULLS FIRST")
