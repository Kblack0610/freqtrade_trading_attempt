-- The system's orders at a broker's paper API (lab/stages/execute.py, its only writer; tr-716). One order per book,
-- decision day and instrument: the key is what stops a second run the same day from sending it again.
CREATE TABLE system_orders (
    book        text NOT NULL,
    day         date NOT NULL,                  -- the paper day that decided it, as in system_fills
    instrument  text NOT NULL,
    client_id   text NOT NULL UNIQUE,           -- our id for it at the broker, made from the key
    order_id    text,                           -- the broker's id; NULL until it answers, and for a refused order
    qty         double precision NOT NULL,      -- shares asked for, negative for a sell
    status      text NOT NULL,                  -- 'sending', 'refused', or the broker's own word
    done        boolean NOT NULL DEFAULT false, -- nothing more can happen to it
    error       text,
    sent_at     timestamptz NOT NULL,
    checked_at  timestamptz NOT NULL,           -- the last read of it while it was not done
    filled_qty  double precision NOT NULL DEFAULT 0,
    price       double precision,               -- the average fill price
    filled_at   timestamptz,
    PRIMARY KEY (book, day, instrument)
);

-- What the broker held when the book's day was executed, zero included.
CREATE TABLE system_broker_held (
    book        text NOT NULL,
    day         date NOT NULL,
    instrument  text NOT NULL,
    held        double precision NOT NULL,
    PRIMARY KEY (book, day, instrument)
);

-- The three comparisons, read by execute.py's report and by web/exporter.py.

-- An order that did not fill whole: one that ended short within the last day, or one still open though its instrument
-- has closed a session since it was sent.
CREATE VIEW system_order_failures AS
SELECT o.* FROM system_orders o
WHERE o.filled_qty <> o.qty
  AND CASE WHEN o.done THEN o.checked_at > now() - interval '1 day'
           ELSE EXISTS (SELECT 1 FROM instrument_prices p WHERE p.instrument = o.instrument AND p.final_at > o.sent_at) END;

-- Shares the broker held beyond the book's own, on the newest day compared.
CREATE VIEW system_held_gaps AS
SELECT b.book, b.day, b.instrument, b.held AS broker_held, p.held AS book_held, b.held - p.held AS gap
FROM system_broker_held b
JOIN system_positions p ON p.book = b.book AND p.run = 'paper' AND p.day = b.day AND p.instrument = b.instrument
WHERE b.day = (SELECT max(day) FROM system_broker_held n WHERE n.book = b.book);

-- The broker's fill price against the book's assumed one for the same decision in the same New York session, in basis
-- points: positive is worse for us, on a buy or a sell.
CREATE VIEW system_price_gaps AS
SELECT o.book, o.day, o.instrument, o.filled_qty, o.price AS broker_price, f.price AS book_price,
       (o.price / f.price - 1) * 1e4 * sign(o.qty) AS cost_bps
FROM system_orders o
JOIN system_fills f ON f.book = o.book AND f.run = 'paper' AND f.day = o.day AND f.instrument = o.instrument
WHERE o.price IS NOT NULL
  AND (o.filled_at AT TIME ZONE 'America/New_York')::date = (f.filled_at AT TIME ZONE 'America/New_York')::date;
