-- The system's nightly diagnostics (lab/crypto/diagnostics.py): per night, strategy, venue and diagnostic, the value, its
-- band (NULL for an open side) and whether it sits in it (NULL without a value). Replaces the suggestions rows as the
-- analysis output about the system (tr-606).
CREATE TABLE system_diagnostics (
    as_of date NOT NULL,
    strategy text NOT NULL,
    exchange text NOT NULL,
    diagnostic text NOT NULL,
    value double precision,
    low double precision,
    high double precision,
    ok boolean,
    PRIMARY KEY (as_of, strategy, exchange, diagnostic)
);
