-- P3 of the Systematic Trading plan (docs/systematic-trading.md Ch9, Ch10): sizing uses one volatility estimator
-- (lab/core/risk.py ewma_vol) and one book target, so the HAR research sleeve and its writer, lab/crypto/vol_target.py,
-- are gone. Its rows leave the dated trade store; its trials rows stay counted.
DELETE FROM walkforward_trades WHERE variant = 'har_target';
