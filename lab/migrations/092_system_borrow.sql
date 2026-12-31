-- A short ETF pays a borrow fee every calendar day (lab/system/sim.py); system_daily.pnl already holds it, this says how much.
ALTER TABLE system_daily ADD COLUMN borrow double precision NOT NULL DEFAULT 0;
