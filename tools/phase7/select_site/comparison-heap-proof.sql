-- Independently verify the complete deterministic comparison heap and its setup.
SELECT count(*) = 2100000 AND count(DISTINCT id) = 2100000
    AND min(id) = 1 AND max(id) = 2100000
    AND coalesce(bool_and(
        aa IS NOT DISTINCT FROM (((hashint8(id * 8 + 1)::bigint + 2147483648) % 62500 - 31250)::smallint)
        AND ab IS NOT DISTINCT FROM (((hashint8(id * 8 + 2)::bigint + 2147483648) % 58640 - 29320)::smallint)
        AND ac IS NOT DISTINCT FROM (((hashint8(id * 8 + 3)::bigint + 2147483648) % 31850 - 15925)::smallint)
        AND ad IS NOT DISTINCT FROM (((hashint8(id * 8 + 4)::bigint + 2147483648) % 51390 - 25695)::smallint)
        AND ae IS NOT DISTINCT FROM (((hashint8(id * 8 + 5)::bigint + 2147483648) % 59120 - 29560)::smallint)
        AND af IS NOT DISTINCT FROM (((hashint8(id * 8 + 6)::bigint + 2147483648) % 51230 - 25615)::smallint)
        AND ag IS NOT DISTINCT FROM (((hashint8(id * 8 + 7)::bigint + 2147483648) % 63870 - 31935)::smallint)
    ), false)
    AND (SELECT count(*) FROM pg_statistic WHERE starelid='public.comparison_heap'::regclass
         AND NOT stainherit AND staattnum BETWEEN 1 AND 8) = 8
    AND (SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend') = 1
    AND NOT EXISTS (SELECT FROM pg_prepared_xacts)
    AND NOT pg_is_in_recovery()
    AND current_setting('autovacuum') = 'off'
    AND current_setting('wal_level') IN ('replica', 'logical')
FROM public.comparison_heap;
