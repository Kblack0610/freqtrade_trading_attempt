-- Paper tiers (lab/crypto/tiers.py): each strategy x venue's moves between the rungs of the paper ladder, appended
-- nightly by the analysis and never rewritten. from_tier is '' on a strategy x venue's first tier.
CREATE TABLE tier_moves (
    id         bigserial PRIMARY KEY,
    strategy   text NOT NULL,
    exchange   text NOT NULL,
    day        date NOT NULL,
    from_tier  text NOT NULL CHECK (from_tier IN ('', 'shadow', 'candidate', 'roster', 'retired')),
    to_tier    text NOT NULL CHECK (to_tier IN ('shadow', 'candidate', 'roster', 'retired')),
    reason     text NOT NULL
);
CREATE INDEX tier_moves_pair ON tier_moves (strategy, exchange, id DESC);

-- The current tier is the newest move, so the log is the one record.
CREATE VIEW tiers AS
SELECT DISTINCT ON (strategy, exchange) strategy, exchange, to_tier AS tier, from_tier, day, reason
FROM tier_moves ORDER BY strategy, exchange, id DESC;
