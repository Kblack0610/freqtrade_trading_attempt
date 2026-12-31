-- When a system_daily row was written. The paper book's newest one is its last good pass: lab/money/watcher.py reads it
-- as the book's seen_at, and home-config TraderSystemPassLate fires past [watcher] book_late_seconds.
-- A third book joins 'paper' and 'backtest': 'replay', the paper days replayed flat from the paper's first day on the
-- closes stored now (lab/system/run.py), rewritten on every pass; the exporter's drift is paper against it.
ALTER TABLE system_daily ADD COLUMN written_at timestamptz NOT NULL DEFAULT now();
