-- Settled markets copied to the object store, one writer: lab/events/archive.py. One row per venue and UTC settle date,
-- written once the date's three objects (markets, outcomes, resolutions) have read back equal to what was written.
CREATE TABLE market_archive (
    venue        text NOT NULL,
    date         date NOT NULL,            -- the UTC day of resolutions.settled_at
    rows         bigint NOT NULL,          -- rows the three objects hold together
    archived_at  timestamptz NOT NULL,     -- the moment the live rows were read
    pruned_rows  bigint,                   -- rows deleted from Postgres, null while it still holds the date
    pruned_at    timestamptz,              -- set: the objects own the date
    PRIMARY KEY (venue, date)
);
