-- Per scored strategy: the inputs of its quarter-Kelly ceiling (lab/crypto/book.py kelly_ceiling), rebuilt by book.py beside
-- `book`. mu is 12 x the mean of its tuned out-of-sample monthly returns, years its fold months / 12, sigma the
-- annualized volatility of the [book] kelly_basket coins (one value, the same on every row; NULL with no closes).
CREATE TABLE book_edge (
    strategy     text NOT NULL,
    exchange     text NOT NULL,
    mu           double precision NOT NULL,
    years        double precision NOT NULL,
    sigma        double precision,
    computed_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (strategy, exchange)
);
