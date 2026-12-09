"""Each EWMAC variation of the system as its own daily would-have return series (tr-604, for /calendar).

For a venue and a variation (fast span n, slow 4n, family.toml [forecast] weights), per whitelisted pair on daily
candles: the variation's forecast alone (lab/forecasts.py ewmac, floored at 0 for spot, capped at 20) sizes the
position exactly as the system does (lab/core/risk.py position_value: the book's volatility target, forecast over 10,
the instrument weight and the IDM), held over the next day. The venue's day is the sum over pairs. It is a would-have
series before costs and without the inertia buffer or the instrument filter, so a rule's days are comparable
side by side; the system's own result still comes from its backtest in strategy_daily.

lab/crypto/analyze.py runs it after the derived tables and rebuilds `variation_daily`.
"""

import tomllib
from pathlib import Path

import pandas as pd

from lab import forecasts
from lab.core import db, risk
from lab.families import generate

FAMILY = Path(__file__).resolve().parents[2] / "user_data" / "strategies" / "system" / "family.toml"
COLS = ["variation", "exchange", "day", "ret"]


def label(fast: int) -> str:
    return f"{fast}:{4 * fast}"


def system_family() -> dict:
    return tomllib.loads(FAMILY.read_text(encoding="utf-8"))


def system(fam: dict) -> str:
    """The system's strategy name, its rows in strategy_daily."""
    return generate.rungs(fam)[0][0]


def variation_labels(fam: dict) -> list[str]:
    """The variations in family.toml's order, as variation_daily names them."""
    return [label(int(fast)) for fast in fam["forecast"]["weights"]]


def pair_returns(close: pd.Series, fast: int, target: float, weight: float, idm: float) -> pd.Series:
    """One pair's daily return on capital from one variation: yesterday's position times today's price change."""
    close = close.astype(float)
    vol = risk.price_vol(close) * (risk.YEAR ** 0.5)
    f = forecasts.ewmac(close, fast).clip(lower=0.0)
    frac = pd.Series([risk.position_value(1.0, target, a, b, weight, idm) for a, b in zip(f, vol)], index=close.index)
    return (frac.shift(1) * close.pct_change()).dropna()


def venue_returns(closes: dict[str, pd.Series], fast: int, target: float, weight: float, idm: float) -> pd.Series:
    """The venue's day: the pairs' returns summed, a pair with no price that day counting zero."""
    parts = [pair_returns(c, fast, target, weight, idm) for c in closes.values() if len(c) > 1]
    return pd.concat(parts, axis=1).fillna(0.0).sum(axis=1) if parts else pd.Series(dtype=float)


def series_rows(files: dict[str, dict[str, Path]], cfg: dict) -> list[dict]:
    """files: exchange -> pair -> its daily candle file."""
    fam = system_family()
    _, idm = generate.multipliers(fam)
    weight, target = 1 / fam["instruments"]["count"], generate.book_target()
    out = []
    for ex, pairs in sorted(files.items()):
        closes = {}
        for p, f in pairs.items():
            if f.exists():
                c = pd.read_feather(f, columns=["date", "close"])
                closes[p] = pd.Series(c["close"].to_numpy(), index=pd.to_datetime(c["date"], utc=True).dt.date)
        for fast in fam["forecast"]["weights"]:
            ret = venue_returns(closes, int(fast), target, weight, idm)
            out += [{"variation": label(int(fast)), "exchange": ex, "day": d, "ret": float(r)} for d, r in ret.items()]
    return out


def store_variations(conn, files: dict[str, dict[str, Path]], cfg: dict) -> dict:
    """Rebuilds variation_daily from the venues' daily candle files."""
    data = series_rows(files, cfg)

    def rebuild():
        conn.execute("DELETE FROM variation_daily")
        with conn.cursor() as cur:
            cur.executemany("INSERT INTO variation_daily (variation, exchange, day, ret) VALUES (%(variation)s, %(exchange)s,"
                            " %(day)s, %(ret)s)", data)
    db.atomically(conn, rebuild)
    return {"variation_days": len(data), "variations": sorted({r["variation"] for r in data})}
