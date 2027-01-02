import os

import pytest

TABLES = ("instrument_prices, system_books, system_forecasts, system_positions, system_fills, system_daily, system_diagnostics, strategy_diversification, variation_daily, input_readings, decisions, decision_funnel, call_rule_events, call_scores, calls, residual_clusters, residual_venues, venue_budgets, vol_forecasts, mixture_daily, mixtures, vol_scores, vol_verdict, market_category_results, readiness, broker_balances, wallet_balances, bankroll, demo_orders, paper_orders, paper_accounts, market_backtests, market_archive, market_archive_runs, market_backfill, market_link_asks, market_links, market_sweeps, resolutions, outcomes, markets, venues, benchmarks, book, book_stops, book_days, book_edge, watch, walkforward_trades, walkforward, overfit, strategies, backtest_trades, backtest_chunks, strategy_daily, strategy_windows, estimates, regimes, "
          "correlations, bias_checks, data_coverage, pair_closes, pair_windows, pair_listings, funding_rates, open_interest, runs, bot_snapshots, bot_trades, bots")


@pytest.fixture
def conn():
    """A migrated, empty trader schema. Needs DATABASE_URL pointing at a throwaway database."""
    if not os.environ.get("DATABASE_URL"):
        pytest.skip("DATABASE_URL not set")
    from lab.core import db
    from lab import migrate

    assert migrate.main() == 0
    with db.connect(autocommit=True) as c:
        c.execute(f"TRUNCATE {TABLES} RESTART IDENTITY CASCADE")
        yield c


@pytest.fixture
def restarting(conn):
    """A Reconnecting whose server ends its backend as each write block opens its cursor, as a Postgres restart
    mid-write does; the block's rerun is let through. `cuts` counts the backends ended."""
    from lab.core import db

    class Restarting(db.Reconnecting):
        calls = cuts = 0

        def cursor(self, *args, **kwargs):
            cur = super().cursor(*args, **kwargs)
            Restarting.calls += 1
            if Restarting.calls % 2:
                Restarting.cuts += 1
                conn.execute("SELECT pg_terminate_backend(%s)", (self.conn.info.backend_pid,))
            return cur

    return Restarting


def pytest_collection_modifyitems(config, items):
    """CI runs the suite in TEST_SHARDS parallel jobs: this one keeps every TEST_SHARDS-th test from TEST_SHARD.

    Round-robin over the collected order, so the shards stay even as tests are added with no weights file to drift.
    Unset, every test runs. Each shard has its own database, so the schema truncation in `conn` cannot cross shards.
    """
    shards = int(os.environ.get("TEST_SHARDS", "1"))
    if shards < 2:
        return
    try:
        shard = int(os.environ["TEST_SHARD"])
    except (KeyError, ValueError):
        raise pytest.UsageError("TEST_SHARDS is set, so TEST_SHARD must be an integer")
    if not 0 <= shard < shards:
        raise pytest.UsageError(f"TEST_SHARD {shard} outside 0..{shards - 1}")
    kept = items[shard::shards]
    keep = set(kept)
    config.hook.pytest_deselected(items=[i for i in items if i not in keep])
    items[:] = kept
