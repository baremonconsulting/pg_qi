-- Run only in a private, stopped-copy measurement cluster before loading a site.
-- All heaps have the same columns and 2,100,000 unique, ordered ids.
BEGIN;
CREATE TABLE comparison_equal (LIKE comparison_heap);
INSERT INTO comparison_equal SELECT * FROM comparison_heap ORDER BY id;

CREATE TABLE comparison_low (LIKE comparison_heap);
INSERT INTO comparison_low
SELECT id, (id % 16)::smallint, (id % 32)::smallint, (id % 64)::smallint,
       (id % 128)::smallint, (id % 256)::smallint, (id % 512)::smallint,
       (id % 1024)::smallint
FROM comparison_heap ORDER BY id;

CREATE TABLE comparison_skew (LIKE comparison_heap);
INSERT INTO comparison_skew
SELECT id, CASE WHEN id % 20 = 0 THEN aa ELSE 0 END,
       CASE WHEN id % 20 = 0 THEN ab ELSE 0 END,
       CASE WHEN id % 20 = 0 THEN ac ELSE 0 END,
       CASE WHEN id % 20 = 0 THEN ad ELSE 0 END,
       CASE WHEN id % 20 = 0 THEN ae ELSE 0 END,
       CASE WHEN id % 20 = 0 THEN af ELSE 0 END,
       CASE WHEN id % 20 = 0 THEN ag ELSE 0 END
FROM comparison_heap ORDER BY id;

CREATE TABLE comparison_null (LIKE comparison_heap);
INSERT INTO comparison_null
SELECT id, CASE WHEN ((id - 1) / 20) % 4 = 0 THEN NULL ELSE aa END,
       ab, ac, ad, ae, af, ag
FROM comparison_skew ORDER BY id;
COMMIT;
VACUUM (FREEZE, ANALYZE) comparison_equal, comparison_low, comparison_skew, comparison_null;
