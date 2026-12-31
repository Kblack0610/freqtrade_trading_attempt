-- tr-675: DevilStra and GodStraNew are deleted. DevilStra crashed the lookahead check, so it was never marked biased
-- and walk-forward tuned it as a candidate; candidates() now needs a clean verdict. Their folds go (walkforward_trades
-- and walkforward_daily cascade); their trials rows stay. calibration_scratch holds what the calibration job tr-606
-- deleted left behind; nothing reads it. The trader-postgres-backup dump holds both if ever wanted.
DELETE FROM walkforward WHERE strategy IN ('DevilStra', 'GodStraNew');
DROP SCHEMA IF EXISTS calibration_scratch CASCADE;
