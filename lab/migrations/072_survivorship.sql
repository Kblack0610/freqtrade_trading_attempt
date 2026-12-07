-- lab/crypto/survivorship.py: a tuned fold's test month rerun over the pairs its venue listed at the month's start
-- (pair_listings), delisted ones included, with the coverage of their candles. NULL until rerun; walkforward.store
-- clears it when the fold itself reruns. confidence.py's survivorship gate reads it.
ALTER TABLE walkforward ADD COLUMN survivorship jsonb;
