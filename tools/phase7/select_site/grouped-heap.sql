CREATE EXTENSION pg_duckdb;
CREATE EXTENSION pg_qi;
CREATE TABLE grouped_heap(id bigint, bucket smallint, amount smallint,
                          aa smallint, ab smallint, ac smallint, ad smallint,
                          ae smallint, af smallint, ag smallint);
INSERT INTO grouped_heap
SELECT i,
       CASE WHEN i % 11 = 0 THEN NULL ELSE ((hashint8(i)::bigint + 2147483648) % 65536 - 32768)::smallint END,
       CASE WHEN i % 7 = 0 OR i % 19 = 0 THEN NULL
            WHEN i % 7 = 1 THEN 32767 WHEN i % 7 = 2 THEN -32768
            ELSE (i * 17) % 65536 - 32768 END::smallint,
       CASE WHEN i % 13 = 0 THEN NULL ELSE ((hashint8(i * 8 + 1)::bigint + 2147483648) % 4096 - 2048)::smallint END,
       CASE WHEN i % 23 = 0 THEN NULL ELSE ((hashint8(i * 8 + 2)::bigint + 2147483648) % 6144 - 3072)::smallint END,
       CASE WHEN i % 17 = 0 THEN NULL ELSE ((hashint8(i * 8 + 3)::bigint + 2147483648) % 8192 - 4096)::smallint END,
       CASE WHEN i % 29 = 0 THEN NULL ELSE ((hashint8(i * 8 + 4)::bigint + 2147483648) % 3072 - 1536)::smallint END,
       CASE WHEN i % 31 = 0 THEN NULL ELSE ((hashint8(i * 8 + 5)::bigint + 2147483648) % 7168 - 3584)::smallint END,
       CASE WHEN i % 37 = 0 THEN NULL ELSE ((hashint8(i * 8 + 6)::bigint + 2147483648) % 5120 - 2560)::smallint END,
       CASE WHEN i % 41 = 0 THEN NULL ELSE ((hashint8(i * 8 + 7)::bigint + 2147483648) % 2048 - 1024)::smallint END
  FROM generate_series(1, 2100000) AS i;
VACUUM (FREEZE, ANALYZE) grouped_heap;
SELECT count(*), pg_relation_size('grouped_heap') FROM grouped_heap;
