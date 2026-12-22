-- ar-11190: the exporter's DECISIONS and UNTRACED queries plan as index-only scans only while the visibility map of
-- decisions is set. The 2026-12-18 restore left it empty (relallvisible 0), so both seq-scanned the 1.6 GB table and
-- each scrape read 4.8 GB, which stalled msi-b550's disk (NodeIoPressure). Autovacuum's default (20% new rows)
-- would not have come back for days; 2% is about 20k rows, under a day. The setting is in pg_dump's output, so a
-- restored table repairs its own map.
-- Revert is ALTER TABLE decisions RESET (autovacuum_vacuum_insert_scale_factor).
ALTER TABLE decisions SET (autovacuum_vacuum_insert_scale_factor = 0.02);
