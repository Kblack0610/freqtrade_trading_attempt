"""Negative control for the copies job (ar-5454): a copy of the market_backtests write in lab/stocks/backtest.py. Reverted."""


def write_backtest(conn, family, venue, variant, params, s, e, res, t, out, ev, trials, Jsonb):
    conn.execute(
        """INSERT INTO market_backtests (family, venue, variant, params, start_at, end_at, orders, fills, trades,
               open_fills, metrics, returns, events, daily, expectancy, expectancy_lo, expectancy_hi, dsr, trials,
               computed_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
           ON CONFLICT (family, venue, variant, start_at) DO UPDATE SET params = EXCLUDED.params,
               end_at = EXCLUDED.end_at, orders = EXCLUDED.orders, fills = EXCLUDED.fills, trades = EXCLUDED.trades,
               open_fills = EXCLUDED.open_fills, metrics = EXCLUDED.metrics, returns = EXCLUDED.returns,
               events = EXCLUDED.events, daily = EXCLUDED.daily, expectancy = EXCLUDED.expectancy,
               expectancy_lo = EXCLUDED.expectancy_lo, expectancy_hi = EXCLUDED.expectancy_hi, dsr = EXCLUDED.dsr,
               trials = EXCLUDED.trials, computed_at = now()""",
        (family, venue, variant, Jsonb(params), s, e, res.orders, res.orders, len(t), res.open_fills,
         Jsonb(out["metrics"]), ev["returns"].tolist(), t["close_date"].dt.strftime("%Y-%m-%d").tolist(), out["daily"].tolist(), ev["mean"],
         ev["lo"], ev["hi"], out["dsr"], trials))
