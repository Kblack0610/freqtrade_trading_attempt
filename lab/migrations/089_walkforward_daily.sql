-- tr-670: each walk-forward test month's days marked to market, stored per fold (lab/crypto/walkforward.py marked), in
-- place of the view that summed closed trades' profit ratios by close day. That view showed a position held for months
-- only on the day it closed, and none still open at the month's end, so a system that holds and resizes looked idle on
-- most days. ret is the day's change in equity, a position still open at the end valued at the last day's close; trades
-- counts the trades that closed that day. Every fold reruns once (robustness.IMPLEMENTATION changed) and fills its days;
-- until it does, a fold has none, so read a verdict only from a run with folds_left 0.
DROP VIEW walkforward_daily;
CREATE TABLE walkforward_daily (
    strategy   text NOT NULL,
    exchange   text NOT NULL,
    variant    text NOT NULL CHECK (variant IN ('base', 'tuned')),
    fold_start date NOT NULL,
    day        date NOT NULL,
    ret        double precision NOT NULL,
    trades     integer NOT NULL,
    PRIMARY KEY (strategy, exchange, variant, day),
    FOREIGN KEY (strategy, exchange, fold_start) REFERENCES walkforward ON DELETE CASCADE
);
