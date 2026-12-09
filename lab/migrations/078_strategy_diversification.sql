CREATE TABLE strategy_diversification (
    strategy text NOT NULL,
    exchange text NOT NULL,
    multiplier double precision,
    rho double precision,
    days integer NOT NULL,
    peers text[] NOT NULL,
    as_of date,
    unavailable_reason text,
    PRIMARY KEY (strategy, exchange)
);
