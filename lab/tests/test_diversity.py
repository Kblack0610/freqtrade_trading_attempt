import datetime as dt

import numpy as np
import pandas as pd

from lab.crypto import diversity

def test_shipped_config_loads():
    cfg = diversity.config()
    assert 0 < cfg["max_rho"] < 1 and 0 < cfg["payoff_haircut"] <= 1


def test_residuals_take_out_btc_by_its_beta_and_keep_what_is_left():
    days = [dt.date(2026, 1, 1) + dt.timedelta(days=i) for i in range(120)]
    rng = np.random.default_rng(3)
    btc = pd.Series(rng.normal(0, 0.03, len(days)), index=pd.to_datetime(days))
    own = rng.normal(0, 0.01, len(days))
    returns = pd.DataFrame({("S", "x"): 1.5 * btc.to_numpy() + own, ("Flat", "x"): own}, index=days)
    got = diversity.residuals(returns, btc)
    # Negative control: before, S tracks BTC; after, it is the series' own part and no longer does.
    assert returns[("S", "x")].corr(pd.Series(btc.to_numpy(), index=days)) > 0.9
    assert abs(got[("S", "x")].corr(btc)) < 0.1
    assert got[("S", "x")].corr(got[("Flat", "x")]) > 0.95
    assert diversity.residuals(pd.DataFrame(), btc).empty


def test_clusters_join_what_moves_together_and_keep_the_rest_apart():
    rng = np.random.default_rng(7)
    days = pd.date_range("2026-01-01", periods=200, freq="D")
    a, b = rng.normal(0, 0.01, len(days)), rng.normal(0, 0.01, len(days))
    resid = pd.DataFrame({("A1", "x"): a + rng.normal(0, 0.003, len(days)), ("A2", "x"): a + rng.normal(0, 0.003, len(days)),
                          ("A3", "x"): -a + rng.normal(0, 0.003, len(days)), ("B", "x"): b,
                          ("Short", "x"): pd.Series(a[:20], index=days[:20])}, index=days)
    got = diversity.clusters(resid, 0.5, 60)
    # A1, A2 and the mirror A3 are one bet (|rho| cut); B is its own; Short shares too few days to join anything.
    assert got[("A1", "x")] == got[("A2", "x")] == got[("A3", "x")] == 1
    assert len({got[("B", "x")], got[("Short", "x")], 1}) == 3
    # Negative control: with the cut at 0.99 nothing is close enough, so every series is alone.
    assert len(set(diversity.clusters(resid, 0.99, 60).values())) == 5
    assert diversity.clusters(resid[[("B", "x")]], 0.5, 60) == {("B", "x"): 1}
