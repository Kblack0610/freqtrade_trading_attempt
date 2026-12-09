"""Candidate-versus-league reporting through the nightly row builder and refresh."""
import datetime as dt
import math

import numpy as np
import pandas as pd
import pytest

from lab.crypto import analyze


DAYS = pd.date_range("2025-01-01", periods=80).date
X = np.tile([-0.01, -0.01, 0.01, 0.01], 20)
Y = np.tile([-0.01, 0.01, -0.01, 0.01], 20)


def daily(values, days=DAYS):
    return pd.DataFrame({"day": days, "ret": values, "pnl": 0.0, "trades": 0})


def candidate(series, league):
    return next(r for r in analyze.diversification_rows(series, league) if (r["strategy"], r["exchange"]) == ("A", "venue"))


@pytest.mark.parametrize("peer,rho,multiplier", [(X, 1, 1), (Y, 0, math.sqrt(2)), (-X, -1, math.sqrt(2))])
def test_known_combinations(peer, rho, multiplier):
    row = candidate({("A", "venue"): daily(X), ("B", "venue"): daily(peer)}, {"B"})
    assert row["rho"] == pytest.approx(rho, abs=1e-14)
    assert row["multiplier"] == pytest.approx(multiplier)
    assert row["days"] == 80 and row["peers"] == ["B"]
    assert row["as_of"] == DAYS[-1] and row["unavailable_reason"] is None


def test_self_exclusion_exchange_isolation_and_league_membership():
    series = {("A", "venue"): daily(X), ("B", "elsewhere"): daily(X),
              ("C", "venue"): daily(X), ("D", "venue"): daily(-X)}
    row = candidate(series, {"A", "B", "D"})
    assert row["peers"] == ["D"] and row["rho"] == pytest.approx(-1)
    assert candidate(series, {"A", "B"})["unavailable_reason"] == "no_eligible_peers"


def test_peers_have_equal_weights_without_volatility_scaling():
    row = candidate({("A", "venue"): daily(X), ("B", "venue"): daily(X),
                     ("C", "venue"): daily(4 * Y)}, {"B", "C"})
    assert row["rho"] == pytest.approx(1 / math.sqrt(17))
    assert row["peers"] == ["B", "C"]


def test_alignment_uses_common_finite_dates_before_averaging():
    a, b, c = daily(X), daily(X + Y), daily(-X + 2 * Y)
    b.loc[4, "ret"] = float("inf")
    c.loc[5, "ret"] = float("nan")
    a.loc[6, "ret"] = -float("inf")
    c = c.iloc[2:]
    row = candidate({("A", "venue"): a, ("B", "venue"): b.sample(frac=1, random_state=1),
                     ("C", "venue"): c}, {"B", "C"})
    keep = [i for i in range(2, 80) if i not in {4, 5, 6}]
    assert row["days"] == 75
    assert row["rho"] == pytest.approx(pd.Series(X[keep]).corr(pd.Series(1.5 * Y[keep])))


def test_latest_candidate_dates_bound_the_window(monkeypatch):
    monkeypatch.setattr(analyze, "CORR_DAYS", 60)
    peer = np.concatenate([X[:20], -X[20:]])
    row = candidate({("A", "venue"): daily(X).iloc[::-1], ("B", "venue"): daily(peer)}, {"B"})
    assert row["days"] == 60 and row["rho"] == pytest.approx(-1)
    assert row["as_of"] == DAYS[-1]


@pytest.mark.parametrize("n,reason", [(59, "no_eligible_peers"), (60, None)])
def test_minimum_day_boundary(n, reason):
    row = candidate({("A", "venue"): daily(X), ("B", "venue"): daily(Y).iloc[:n]}, {"B"})
    assert row["unavailable_reason"] == reason
    assert row["peers"] == ([] if n == 59 else ["B"])
    assert row["days"] == (80 if n == 59 else 60)


def test_pairwise_eligible_peers_can_have_too_few_common_days():
    row = candidate({("A", "venue"): daily(X), ("B", "venue"): daily(Y).iloc[:60],
                     ("C", "venue"): daily(Y).iloc[20:]}, {"B", "C"})
    assert row["unavailable_reason"] == "insufficient_common_days"
    assert row["days"] == 40 and row["peers"] == ["B", "C"]
    assert row["multiplier"] is None and row["rho"] is None


@pytest.mark.parametrize("values,reason", [(np.zeros(80), "zero_candidate_variance"),
                                            (np.full(80, 0.1), "zero_candidate_variance"),
                                            (X, "zero_basket_variance")])
def test_zero_variance(values, reason):
    row = candidate({("A", "venue"): daily(values), ("B", "venue"): daily(Y),
                     ("C", "venue"): daily(-Y)}, {"B", "C"})
    assert row["unavailable_reason"] == reason and row["multiplier"] is None
    assert row["days"] == 80 and row["peers"] == ["B", "C"]


def test_ineligible_constant_short_and_nonfinite_peers():
    row = candidate({("A", "venue"): daily(X), ("B", "venue"): daily(np.full(80, 0.1)),
                     ("C", "venue"): daily(Y).iloc[:59], ("D", "venue"): daily(np.full(80, np.inf))},
                    {"B", "C", "D"})
    assert row["unavailable_reason"] == "no_eligible_peers"
    assert row["multiplier"] is None and row["rho"] is None and row["peers"] == []


def test_empty_candidate():
    row = candidate({("A", "venue"): daily(X).iloc[:0], ("B", "venue"): daily(Y)}, {"B"})
    assert row["as_of"] is None and row["days"] == 0
    assert row["unavailable_reason"] == "no_eligible_peers"


def test_nonfinite_correlation_is_unavailable(monkeypatch):
    monkeypatch.setattr(pd.Series, "corr", lambda *a, **k: float("nan"))
    row = candidate({("A", "venue"): daily(X), ("B", "venue"): daily(Y)}, {"B"})
    assert row["unavailable_reason"] == "nonfinite_rho"
    assert row["multiplier"] is None and row["rho"] is None
    assert row["days"] == 80 and row["peers"] == ["B"]


def test_nightly_refresh_persists_values_reasons_and_replaces_stale_rows(conn, monkeypatch):
    series = {("A", "venue"): daily(X), ("B", "venue"): daily(-X), ("A", "elsewhere"): daily(X)}
    conn.execute("INSERT INTO bots (name, strategy, exchange) VALUES ('peer', 'B', 'venue')")
    monkeypatch.setattr(analyze, "measured", lambda conn, close, overlays=False: ({}, []) if overlays else (series, []))
    monkeypatch.setattr(analyze, "daily_close", lambda coin: pd.Series(dtype=float))
    assert analyze.derive(conn)["strategy_diversification"] == 3
    row = conn.execute("SELECT multiplier, rho, days, peers, as_of, unavailable_reason "
                       "FROM strategy_diversification WHERE strategy = 'A' AND exchange = 'venue'").fetchone()
    assert row == (pytest.approx(math.sqrt(2)), pytest.approx(-1), 80, ['B'], dt.date(2025, 3, 21), None)
    assert conn.execute("SELECT multiplier, unavailable_reason, days, cardinality(peers) "
                        "FROM strategy_diversification WHERE exchange = 'elsewhere'").fetchone() == (None, 'no_eligible_peers', 80, 0)
    del series['B', 'venue']
    del series['A', 'elsewhere']
    analyze.derive(conn)
    assert conn.execute("SELECT strategy, exchange, multiplier, rho, unavailable_reason "
                        "FROM strategy_diversification").fetchall() == [('A', 'venue', None, None, 'no_eligible_peers')]
    assert conn.execute("SELECT count(*) FROM correlations").fetchone()[0] == 0
    series.clear()
    analyze.derive(conn)
    assert conn.execute("SELECT count(*) FROM strategy_diversification").fetchone()[0] == 0
