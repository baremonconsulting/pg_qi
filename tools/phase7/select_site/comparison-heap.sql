CREATE EXTENSION pg_duckdb;
CREATE EXTENSION pg_qi;
CREATE TABLE comparison_heap(id bigint, aa smallint, ab smallint, ac smallint, ad smallint,
                              ae smallint, af smallint, ag smallint);
INSERT INTO comparison_heap
SELECT i,
       ((hashint8(i * 8 + 1)::bigint + 2147483648) % 62500 - 31250)::smallint,
       ((hashint8(i * 8 + 2)::bigint + 2147483648) % 58640 - 29320)::smallint,
       ((hashint8(i * 8 + 3)::bigint + 2147483648) % 31850 - 15925)::smallint,
       ((hashint8(i * 8 + 4)::bigint + 2147483648) % 51390 - 25695)::smallint,
       ((hashint8(i * 8 + 5)::bigint + 2147483648) % 59120 - 29560)::smallint,
       ((hashint8(i * 8 + 6)::bigint + 2147483648) % 51230 - 25615)::smallint,
       ((hashint8(i * 8 + 7)::bigint + 2147483648) % 63870 - 31935)::smallint
  FROM generate_series(1, 2100000) AS i;
VACUUM (FREEZE, ANALYZE) comparison_heap;
SELECT count(*), pg_relation_size('comparison_heap') FROM comparison_heap;
