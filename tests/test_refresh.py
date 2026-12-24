from datetime import date, timedelta

import pandas as pd

from backend.ingest.symbol_master import register_holdings
from backend.ingest.zerodha import ZerodhaClient
from backend.models import Holding
from backend.pipeline.gate import evaluate_gate
from backend.pipeline.refresh import Refresher
from tests.conftest import TODAY, FakeSource, make_bars
from tests.test_ingest import FakeKite


def seed_us(db):
    hs = [Holding("US", "AAPL", 5, 150.0, "USD", "us_csv"), Holding("US", "MSFT", 2, 300.0, "USD", "us_csv")]
    register_holdings(db, hs)
    db.replace_positions("us_csv", hs)


def make_refresher(db, settings, sources, zerodha=None, actions_source=None, today=TODAY):
    return Refresher(db, settings, source_provider=lambda: (lambda info: sources), zerodha=zerodha,
                     actions_source=actions_source or FakeSource("yf-actions"), metadata_fetch=None,
                     today=lambda: today)


def test_full_load_then_gate_passes(db, settings, two_years_ago):
    seed_us(db)
    series = {"US:AAPL": make_bars(two_years_ago, TODAY, seed=1), "US:MSFT": make_bars(two_years_ago, TODAY, seed=2)}
    r = make_refresher(db, settings, [FakeSource("yfinance", series)])
    run_id, summary = r.run("US")
    assert summary.status == "ok" and summary.loaded == 2
    assert db.get_run(run_id)["status"] == "ok"
    gate = evaluate_gate(db)
    assert gate["passed"] and gate["counts"] == {"total": 2, "pass": 2, "warn": 0, "fail": 0}


def test_incremental_fetch_only_asks_for_recent_days(db, settings, two_years_ago):
    seed_us(db)
    series = {"US:AAPL": make_bars(two_years_ago, TODAY), "US:MSFT": make_bars(two_years_ago, TODAY)}
    src = FakeSource("yfinance", series)
    make_refresher(db, settings, [src], today=TODAY - timedelta(days=7)).run("US")
    src.calls.clear()
    make_refresher(db, settings, [src], today=TODAY).run("US")
    assert all(start >= TODAY - timedelta(days=20) for _, start, _ in src.calls)
    assert db.price_range("US:AAPL")[1] == TODAY


def test_new_split_triggers_full_reload(db, settings, two_years_ago):
    seed_us(db)
    ex = TODAY - timedelta(days=2)
    pre = make_bars(two_years_ago, TODAY)
    src = FakeSource("yfinance", {"US:AAPL": pre, "US:MSFT": pre})
    make_refresher(db, settings, [src], today=TODAY - timedelta(days=7)).run("US")
    acts = pd.DataFrame([{"date": ex, "action": "split", "value": 4.0}])
    src.actions = {"US:AAPL": acts}
    src.calls.clear()
    make_refresher(db, settings, [src]).run("US")
    aapl_calls = [c for c in src.calls if c[0] == "US:AAPL"]
    assert len(aapl_calls) == 2 and aapl_calls[1][1] < TODAY - timedelta(days=700)  # second call = full history
    assert db.split_dates("US:AAPL") == [ex]


def test_falls_back_when_primary_fails(db, settings, two_years_ago):
    hs = [Holding("IN", "INFY", 10, 1500.0, "INR", "zerodha", "NSE")]
    register_holdings(db, hs)
    db.replace_positions("zerodha", hs)
    fyers = FakeSource("fyers", fail=True)
    yf = FakeSource("yfinance", {"IN:INFY": make_bars(two_years_ago, TODAY)})
    _, summary = make_refresher(db, settings, [fyers, yf]).run("IN")
    assert summary.sources == {"IN:INFY": "yfinance"}
    assert any("Zerodha not configured" in n for n in summary.holdings_source_notes)


def test_fyers_series_is_split_adjusted_from_yahoo_actions(db, settings, two_years_ago):
    hs = [Holding("IN", "INFY", 10, 1500.0, "INR", "zerodha", "NSE")]
    register_holdings(db, hs)
    db.replace_positions("zerodha", hs)
    ex = date(2026, 6, 1)
    raw = make_bars(two_years_ago, TODAY, split=(ex, 2.0), adjusted=False)
    fyers = FakeSource("fyers", {"IN:INFY": raw})
    yahoo_actions = FakeSource("yfinance", actions={"IN:INFY": pd.DataFrame([{"date": ex, "action": "split", "value": 2.0}])},
                               series={"IN:INFY": make_bars(two_years_ago, TODAY)})
    _, summary = make_refresher(db, settings, [fyers], actions_source=yahoo_actions).run("IN")
    assert summary.sources["IN:INFY"] == "fyers" and not summary.quality_warns
    stored = db.get_prices("IN:INFY")
    clean = make_bars(two_years_ago, TODAY)
    assert abs(stored["close"].iloc[0] - clean["close"].iloc[0]) < 1e-6


def test_switching_source_reloads_whole_series(db, settings, two_years_ago):
    hs = [Holding("IN", "TCS", 1, 3000.0, "INR", "zerodha", "NSE")]
    register_holdings(db, hs)
    db.replace_positions("zerodha", hs)
    yf = FakeSource("yfinance", {"IN:TCS": make_bars(two_years_ago, TODAY, price=50)})
    make_refresher(db, settings, [yf], today=TODAY - timedelta(days=3)).run("IN")
    fyers = FakeSource("fyers", {"IN:TCS": make_bars(two_years_ago, TODAY, price=60)})
    make_refresher(db, settings, [fyers, yf]).run("IN")
    stored = db.get_prices("IN:TCS")
    assert set(stored["source"]) == {"fyers"}


def test_zerodha_holdings_refresh_and_expired_login(db, settings, two_years_ago):
    z = ZerodhaClient("key", "secret", db, kite_factory=FakeKite)
    yf = FakeSource("yfinance", {"IN:INFY": make_bars(two_years_ago, TODAY), "IN:XYZ": make_bars(two_years_ago, TODAY)})
    r = make_refresher(db, settings, [yf], zerodha=z)
    _, s = r.run("IN")
    assert any("login needed" in n for n in s.holdings_source_notes) and s.symbols == 0
    z.complete_login("req")
    _, s = r.run("IN")
    assert s.symbols == 2 and s.loaded == 2
    assert db.fetch_all("SELECT count(*) FROM holdings_snapshot")[0][0] == 2


def test_missing_data_fails_gate(db, settings):
    seed_us(db)
    _, summary = make_refresher(db, settings, [FakeSource("yfinance", {})]).run("US")
    assert summary.status == "failed"
    gate = evaluate_gate(db)
    assert not gate["passed"] and gate["counts"]["fail"] == 2


def test_only_one_refresh_at_a_time(db, settings):
    r = make_refresher(db, settings, [FakeSource("yfinance", {})])
    r.start("US")
    try:
        r.start("US")
    except Exception as e:
        assert "already running" in str(e)
    else:
        raise AssertionError("expected RefreshBusy")



def test_short_stored_history_is_backfilled(db, settings, two_years_ago):
    hs = [Holding("IN", "ONGC", 56, 213.0, "INR", "zerodha", "NSE")]
    register_holdings(db, hs)
    db.replace_positions("zerodha", hs)
    db.upsert_prices("IN:ONGC", make_bars(TODAY - timedelta(days=35), TODAY), "yfinance")
    src = FakeSource("yfinance", {"IN:ONGC": make_bars(two_years_ago, TODAY)})
    make_refresher(db, settings, [src]).run("IN")
    assert src.calls[0][1] == two_years_ago            # asked for the full range, not the last week
    assert db.price_range("IN:ONGC")[2] > 480


def test_full_reload_never_shrinks_stored_history(db, settings, two_years_ago):
    seed_us(db)
    full = make_bars(two_years_ago, TODAY)
    db.upsert_prices("US:AAPL", full, "yfinance")
    db.upsert_prices("US:MSFT", full, "yfinance")
    ex = TODAY - timedelta(days=2)
    short = make_bars(TODAY - timedelta(days=30), TODAY)
    src = FakeSource("yfinance", {"US:AAPL": short, "US:MSFT": full},
                     actions={"US:AAPL": pd.DataFrame([{"date": ex, "action": "dividend", "value": 1.0}])})
    _, summary = make_refresher(db, settings, [src]).run("US")
    assert db.price_range("US:AAPL")[2] >= len(full)  # kept
    assert summary.loaded == 2
