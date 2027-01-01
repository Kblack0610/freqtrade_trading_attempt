-- tr-733: web/exporter.py's UNTRACED looks for paper fills with no decision on every 60s scrape. An order that filled
-- nothing gets a decision too, so the anti-join read all 620k paper entries of decisions_fill (6,435 blocks from disk
-- a scrape on 2027-01-01) to check 47k fills. This index holds only the decisions whose order filled: lab/events/paper.py
-- writes sizing.contracts from the order's own count, in the order's transaction.
-- The build reads the table once (1.85 GB) and holds off decisions writes meanwhile. Revert is DROP INDEX.
CREATE INDEX decisions_filled ON decisions (fill_id)
    WHERE fill_source = 'paper' AND (sizing->>'contracts')::double precision > 0;
