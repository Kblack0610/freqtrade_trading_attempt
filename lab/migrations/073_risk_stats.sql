-- The risk and cost statistics of a window (lab/core/risk.py, docs/systematic-trading.md Ch2, Ch3 and Ch12): the
-- daily returns' skew and plain kurtosis, round trips a year, a year's cost in Sharpe units, the realistic Sharpe
-- and whether the skew is negative. NULL until the window's strategy reruns.
ALTER TABLE strategy_windows ADD COLUMN skew double precision, ADD COLUMN kurtosis double precision,
    ADD COLUMN turnover double precision, ADD COLUMN cost_sr double precision, ADD COLUMN realistic_sr double precision,
    ADD COLUMN negative_skew boolean;
ALTER TABLE overlay_windows ADD COLUMN skew double precision, ADD COLUMN kurtosis double precision,
    ADD COLUMN turnover double precision, ADD COLUMN cost_sr double precision, ADD COLUMN realistic_sr double precision,
    ADD COLUMN negative_skew boolean;
