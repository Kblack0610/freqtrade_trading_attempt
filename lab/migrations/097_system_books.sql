-- Books and runs (lab/system/books.py, epic tr-711). A `book` is now a paper copy of an account (books.toml); the old
-- book names 'paper', 'replay', 'backtest', 'survivorship' and 'survivors' were runs of the one book, and move to the new
-- `run` column. Every stored row becomes book 'main': the old column is renamed and the new one filled by its default, so
-- no row is rewritten (2.7 million of them) and the old keys never see two runs of one day as the same row.
ALTER TABLE system_forecasts RENAME COLUMN book TO run;
ALTER TABLE system_positions RENAME COLUMN book TO run;
ALTER TABLE system_fills RENAME COLUMN book TO run;
ALTER TABLE system_daily RENAME COLUMN book TO run;

ALTER TABLE system_forecasts ADD COLUMN book text NOT NULL DEFAULT 'main', DROP CONSTRAINT system_forecasts_pkey,
    ADD PRIMARY KEY (book, run, day, instrument, rule);
ALTER TABLE system_positions ADD COLUMN book text NOT NULL DEFAULT 'main', DROP CONSTRAINT system_positions_pkey,
    ADD PRIMARY KEY (book, run, day, instrument);
ALTER TABLE system_fills ADD COLUMN book text NOT NULL DEFAULT 'main', DROP CONSTRAINT system_fills_pkey,
    ADD PRIMARY KEY (book, run, day, instrument);
ALTER TABLE system_daily ADD COLUMN book text NOT NULL DEFAULT 'main', DROP CONSTRAINT system_daily_pkey,
    ADD PRIMARY KEY (book, run, day);

-- A writer must name its book.
ALTER TABLE system_forecasts ALTER COLUMN book DROP DEFAULT;
ALTER TABLE system_positions ALTER COLUMN book DROP DEFAULT;
ALTER TABLE system_fills ALTER COLUMN book DROP DEFAULT;
ALTER TABLE system_daily ALTER COLUMN book DROP DEFAULT;

-- Each book's opening day and capital, written once by lab/system/run.py on the book's first pass and never changed:
-- a later deposit does not move it. A book started over is a new book name.
CREATE TABLE system_books (
    book     text PRIMARY KEY,
    opened   date NOT NULL,
    capital  double precision NOT NULL
);
-- main was already running: its opening is its first paper day.
INSERT INTO system_books
SELECT 'main', min(day), (array_agg(equity - pnl ORDER BY day))[1] FROM system_daily WHERE run = 'paper' HAVING count(*) > 0;
