-- The daily close of every binanceus USDT pair pair_windows names, listed and delisted, copied from the lab volume's
-- 1d candles by lab/crypto/listings.py (`store_closes`, its only writer) so the survivorship books of
-- lab/system/survivorship.py read them from here once the volume and the candle jobs are gone. A close is the last
-- trade of the UTC day; only finished days are stored, and a delisted pair's rows stop at its last candle.
CREATE TABLE pair_closes (
    exchange  text NOT NULL,
    pair      text NOT NULL,              -- as pair_windows names it, ADA/USDT
    day       date NOT NULL,              -- the UTC day, final at the next 00:00 UTC
    close     double precision NOT NULL,
    PRIMARY KEY (exchange, pair, day)
);
