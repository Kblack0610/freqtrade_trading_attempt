import ast
from pathlib import Path

from freqtrade.enums import RunMode

from lab.exit_hold import ExitHold

STRATEGIES = Path(__file__).resolve().parents[2] / "user_data" / "strategies"


class Base:
    def confirm_trade_exit(self, pair, trade, order_type, amount, rate, time_in_force, exit_reason, current_time,
                           **kwargs):
        self.base_called = True
        return True


class Strategy(ExitHold, Base):
    def __init__(self, runmode):
        self.dp = type("DP", (), {"runmode": runmode})()


class FakeTrade:
    exit_side = "sell"

    def __init__(self, open_sides=()):
        self.open_sides = open_sides

    def select_order(self, side, is_open):
        assert is_open is True
        return object() if side in self.open_sides else None


def confirm(strategy, trade):
    return strategy.confirm_trade_exit(pair="BTC/USD", trade=trade, order_type="limit", amount=1.0, rate=100.0,
                                       time_in_force="GTC", exit_reason="exit_signal", sell_reason="exit_signal",
                                       current_time=None)


def test_an_open_exit_order_holds_a_new_exit():
    for mode in (RunMode.DRY_RUN, RunMode.LIVE):
        s = Strategy(mode)
        assert confirm(s, FakeTrade(open_sides=("sell",))) is False
        assert not hasattr(s, "base_called")


def test_no_open_exit_order_asks_the_strategy():
    for trade in (FakeTrade(), FakeTrade(open_sides=("buy", "stoploss"))):  # an entry or stoploss order is no exit
        s = Strategy(RunMode.DRY_RUN)
        assert confirm(s, trade) is True and s.base_called


def test_backtests_never_hold():
    for mode in (RunMode.BACKTEST, RunMode.HYPEROPT):
        s = Strategy(mode)
        assert confirm(s, FakeTrade(open_sides=("sell",))) is True and s.base_called


def missing_exit_hold(source: str) -> list[str]:
    """The IStrategy subclasses in a module's source that do not list ExitHold among their bases."""
    return [c.name for c in ast.walk(ast.parse(source)) if isinstance(c, ast.ClassDef)
            and "IStrategy" in (bases := [ast.unparse(b) for b in c.bases]) and "ExitHold" not in bases]


def test_every_strategy_lists_exit_hold():
    files = sorted(STRATEGIES.rglob("*.py"))
    assert len(files) > 100
    missing = {str(f.relative_to(STRATEGIES)): m for f in files if (m := missing_exit_hold(f.read_text()))}
    assert missing == {}, "add ExitHold (lab/exit_hold.py) before IStrategy in each class's bases"


def test_the_coverage_check_finds_a_strategy_without_it():
    assert missing_exit_hold("class A(IStrategy): pass\nclass B(ExitHold, IStrategy): pass\n") == ["A"]
