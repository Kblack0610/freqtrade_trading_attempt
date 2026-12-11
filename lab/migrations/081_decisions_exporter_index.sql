-- ar-8708: web/exporter.py runs DECISIONS (count by league, account, action) and UNTRACED's min(decided_at) of the
-- event_contracts entries on every 60s scrape. Both seq-scanned decisions (1.15 GB of wide jsonb rows), about 2.3 GB
-- of reads a scrape, which stalled asus-laptop's disk (NodeIoPressure). This index serves both as index-only scans
-- (60 MB, built in 4 s on 2026-12-10). lab/migrate.py runs each file in a transaction, so it cannot be CONCURRENTLY.
-- Revert is DROP INDEX.
CREATE INDEX decisions_action ON decisions (league, action, decided_at) INCLUDE (account);
