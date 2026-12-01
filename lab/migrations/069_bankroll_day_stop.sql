-- One $500 ceiling across lanes (docs/pipeline.md, The real-money bar). The bankroll row's cap is now suggest.toml
-- [bankroll] ceiling, and it gains the day stop: day is the UTC day of its first pass, day_open the summed profit then,
-- day_stop the [bankroll] day_stop in dollars. A fall of day_stop from day_open breaches it like the cap does. blind
-- names the money accounts unread past [bankroll] blind_after_seconds, which breach it too (it fails closed).
ALTER TABLE bankroll
    ADD COLUMN day date,
    ADD COLUMN day_open double precision,
    ADD COLUMN day_stop double precision,
    ADD COLUMN blind text[] NOT NULL DEFAULT '{}';

-- A lane account that holds money: its watch row is not dry-run, so the bankroll sums it with the money bots. Set only
-- by a lane's live pass, which nothing deploys yet; every paper league account stays false.
ALTER TABLE paper_accounts ADD COLUMN money boolean NOT NULL DEFAULT false;
