-- The fitting and confidence ratings of a window (lab/core/risk.py, docs/systematic-trading.md Ch3): how its Sharpe
-- was fitted ('in sample' or 'out of sample', which sets the realistic Sharpe's haircut), P(true Sharpe > 0) by the
-- Lo (2002) standard error, and that probability's grade (high, medium, low). NULL until the next analysis run.
ALTER TABLE strategy_windows ADD COLUMN fit_rating text, ADD COLUMN confidence_p double precision,
    ADD COLUMN confidence_grade text;
ALTER TABLE overlay_windows ADD COLUMN fit_rating text, ADD COLUMN confidence_p double precision,
    ADD COLUMN confidence_grade text;
