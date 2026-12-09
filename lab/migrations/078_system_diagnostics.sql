-- tr-606: the nightly analysis writes the system's own health checks per venue (realised against target volatility,
-- the mean absolute forecast), replacing the promote and relegate rows of the deleted suggest module.
CREATE TABLE system_diagnostics (
    exchange text NOT NULL,
    gate     text NOT NULL,
    value    double precision,
    need     text NOT NULL,
    pass     boolean NOT NULL,
    PRIMARY KEY (exchange, gate)
);

-- The modules behind these are gone (suggest, shadow, tiers, markouts, calibration, horizon, scorecard, variants), and
-- nothing reads or writes them. backtest_chunks keeps its overlay column (the key); the setup overlays' rows go.
DELETE FROM backtest_chunks WHERE overlay <> '';
DROP VIEW IF EXISTS tiers;
DROP TABLE IF EXISTS research_events, research_state, overlay_windows, overlay_daily, overlays, suggestions, climate_scorecard, horizon_verdict, markouts,
    calibration, calibration_outcomes, shadow_marks, shadow_accounts, tier_moves;
ALTER TABLE bots DROP COLUMN IF EXISTS overlay;
