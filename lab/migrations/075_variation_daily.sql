-- tr-604: the nightly analysis writes each EWMAC variation of the system (16:64, 32:128, 64:256) as its own daily
-- would-have return series per venue, for the /calendar page (P8 of the Systematic Trading plan). Apart from
-- strategy_daily because a variation is no strategy: confidence, cohorts and calibration read strategy_daily as the league.
CREATE TABLE variation_daily (
    variation  text NOT NULL,
    exchange   text NOT NULL,
    day        date NOT NULL,
    ret        double precision NOT NULL,
    PRIMARY KEY (variation, exchange, day)
);
