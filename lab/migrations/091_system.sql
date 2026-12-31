-- The systematic engine's five tables (lab/system/, epic tr-681). Which instruments and rules exist is the TOML
-- registries' fact; these hold only prices and results, keyed by the registry's instrument and rule names.
-- `book` is the account a row belongs to: 'paper' for the daily pass (lab/system/run.py), 'backtest' for the replay
-- through the same engine call (lab/system/backtest.py), which rewrites its rows on each replay.

-- One writer: lab/system/prices.py.
CREATE TABLE instrument_prices (
    instrument  text NOT NULL,              -- the instruments.toml name, BTC or SPY
    day         date NOT NULL,              -- the ETF's session, or the coin's UTC day
    close       double precision NOT NULL,  -- split- and dividend-adjusted for an ETF; a swap's last price of the day.
                                            -- A changed past close refetches the instrument's whole history
    final_at    timestamptz NOT NULL,       -- when the close became final: 16:00 New York on the ETF's session, 00:00 UTC
                                            -- after the coin's day. A pass reads only closes final before it starts
    funding     double precision,           -- a swap's funding settlements in the day summed, which a long pays; NULL for
                                            -- an ETF and before the stored funding history starts
    fetched_at  timestamptz NOT NULL DEFAULT now(),  -- when this row was last written
    PRIMARY KEY (instrument, day)
);

-- Each rule variation's forecast for each instrument and day, and its weight in the combined forecast (renormalised
-- over the rules that had a value; 0 for a rule shown at weight 0).
CREATE TABLE system_forecasts (
    book        text NOT NULL,
    day         date NOT NULL,
    instrument  text NOT NULL,
    rule        text NOT NULL,              -- the rules.toml name, ewmac16_64
    forecast    double precision NOT NULL,
    weight      double precision NOT NULL,
    PRIMARY KEY (book, day, instrument, rule)
);

-- One instrument's chain on one day, every number lab/system/engine.py's Line carries. Positions are in units of
-- the instrument; values in USD.
CREATE TABLE system_positions (
    book          text NOT NULL,
    day           date NOT NULL,
    instrument    text NOT NULL,
    price         double precision,         -- NULL when missing or stale: the instrument trades nothing that day
    combined      double precision,         -- the combined forecast, capped at 20
    fdm           double precision,
    vol           double precision,         -- annual price volatility, a fraction of price
    cash_at_ten   double precision,         -- capital x volatility target / vol
    weight        double precision NOT NULL,  -- the handcrafted instrument weight, 0 when excluded
    target_value  double precision,         -- before the exposure cap
    target        double precision,         -- after the cap, rounded to whole venue blocks
    held          double precision NOT NULL,
    trade         double precision NOT NULL,
    action        text NOT NULL,            -- buy, sell or hold
    reason        text NOT NULL DEFAULT '', -- why it holds or is out: inside buffer, no price, too expensive
    PRIMARY KEY (book, day, instrument)
);

-- A paper fill: at most one trade per instrument a day.
CREATE TABLE system_fills (
    book        text NOT NULL,
    day         date NOT NULL,
    instrument  text NOT NULL,
    qty         double precision NOT NULL,  -- signed units, a sale negative
    price       double precision NOT NULL,
    cost        double precision NOT NULL,  -- USD paid on the notional, instruments.toml cost_bps
    filled_at   timestamptz NOT NULL,
    PRIMARY KEY (book, day, instrument)
);

-- The book's day: its equity and the multipliers every position of the day shares.
CREATE TABLE system_daily (
    book      text NOT NULL,
    day       date NOT NULL,
    equity    double precision NOT NULL,
    pnl       double precision NOT NULL,    -- the day's change in equity: price moves, funding and costs
    cost      double precision NOT NULL,    -- of which costs
    funding   double precision NOT NULL,    -- of which funding paid (negative) or received
    gross     double precision NOT NULL,    -- the gross position value
    idm       double precision NOT NULL,
    scale     double precision NOT NULL,    -- the exposure cap's factor, 1 when it does not bind
    PRIMARY KEY (book, day)
);
