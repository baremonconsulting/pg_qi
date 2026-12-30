-- Verify every deterministic grouped fixture value, including NULLs, before
-- binding the independently protected physical heap and its statistics.
SELECT count(*) = 2100000 AND count(DISTINCT id) = 2100000
    AND min(id) = 1 AND max(id) = 2100000
    AND coalesce(bool_and(
        bucket IS NOT DISTINCT FROM (CASE WHEN id % 11 = 0 THEN NULL ELSE
            ((hashint8(id)::bigint + 2147483648) % 65536 - 32768)::smallint END)
        AND amount IS NOT DISTINCT FROM ((CASE WHEN id % 7 = 0 OR id % 19 = 0 THEN NULL
            WHEN id % 7 = 1 THEN 32767 WHEN id % 7 = 2 THEN -32768
            ELSE (id * 17) % 65536 - 32768 END)::smallint)
        AND aa IS NOT DISTINCT FROM (CASE WHEN id % 13 = 0 THEN NULL ELSE
            ((hashint8(id * 8 + 1)::bigint + 2147483648) % 4096 - 2048)::smallint END)
        AND ab IS NOT DISTINCT FROM (CASE WHEN id % 23 = 0 THEN NULL ELSE
            ((hashint8(id * 8 + 2)::bigint + 2147483648) % 6144 - 3072)::smallint END)
        AND ac IS NOT DISTINCT FROM (CASE WHEN id % 17 = 0 THEN NULL ELSE
            ((hashint8(id * 8 + 3)::bigint + 2147483648) % 8192 - 4096)::smallint END)
        AND ad IS NOT DISTINCT FROM (CASE WHEN id % 29 = 0 THEN NULL ELSE
            ((hashint8(id * 8 + 4)::bigint + 2147483648) % 3072 - 1536)::smallint END)
        AND ae IS NOT DISTINCT FROM (CASE WHEN id % 31 = 0 THEN NULL ELSE
            ((hashint8(id * 8 + 5)::bigint + 2147483648) % 7168 - 3584)::smallint END)
        AND af IS NOT DISTINCT FROM (CASE WHEN id % 37 = 0 THEN NULL ELSE
            ((hashint8(id * 8 + 6)::bigint + 2147483648) % 5120 - 2560)::smallint END)
        AND ag IS NOT DISTINCT FROM (CASE WHEN id % 41 = 0 THEN NULL ELSE
            ((hashint8(id * 8 + 7)::bigint + 2147483648) % 2048 - 1024)::smallint END)
    ), false)
    AND (SELECT count(*) FROM pg_statistic WHERE starelid='public.grouped_heap'::regclass
         AND NOT stainherit AND staattnum BETWEEN 1 AND 10) = 10
    AND (SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend') = 1
    AND NOT EXISTS (SELECT FROM pg_prepared_xacts)
    AND NOT pg_is_in_recovery()
    AND current_setting('autovacuum') = 'off'
    AND current_setting('wal_level') IN ('replica', 'logical')
FROM public.grouped_heap;
