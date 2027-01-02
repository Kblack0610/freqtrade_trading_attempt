-- The newest `python -m lab.events.archive archive` run over each venue's due dates, one row a venue, for web/exporter.py:
-- counting due dates from resolutions reads 20 MB of its index, 22 s when that is not cached, too slow for a scrape.
CREATE TABLE market_archive_runs (
    venue        text PRIMARY KEY,
    started_at   timestamptz NOT NULL,
    due          int NOT NULL,             -- settle dates due when the run started
    archived     int NOT NULL DEFAULT 0,   -- of those, archived so far
    finished_at  timestamptz               -- when a run last got through the venue's dates; a killed run leaves it
);
