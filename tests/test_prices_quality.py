from datetime import date, datetime, timedelta

import pandas as pd
import pytest

from backend.data.prices import FyersSource, SourceError, YFinanceSource, adjust_for_splits
from backend.data.quality import check_prices, worst_status
from backend.ingest.symbol_master import symbol_for_india, symbol_for_us
from backend.models import IST
from tests.conftest import TODAY, make_bars


def statuses(results):
    return {r.check: r.status for r in results}


# ── quality ──────────────────────────────────────────────────
def test_clean_two_year_series_passes(two_years_ago):
    bars = make_bars(two_years_ago, TODAY)
    res = check_prices(bars, TODAY, 2)
    assert worst_status(res) == "pass", res


def test_quality_flags_each_problem(two_years_ago):
    bars = make_bars(two_years_ago, TODAY - timedelta(days=10))           # stale
    bars = bars.drop(index=range(100, 125)).reset_index(drop=True)          # 5-week gap
    bars.loc[300, "close"] = bars.loc[299, "close"] * 1.6                   # unexplained jump
    bars.loc[300, "high"] = bars.loc[300, "close"] * 1.01
    bars.loc[301, "low"] = -1                                               # impossible value
    s = statuses(check_prices(bars, TODAY, 2))
    assert s["freshness"] == "fail"
    assert s["max_gap"] == "fail"
    assert s["price_jumps"] == "warn"
    assert s["valid_values"] == "fail"


def test_short_history_is_warning_not_failure():
    bars = make_bars(TODAY - timedelta(days=200), TODAY)
    s = statuses(check_prices(bars, TODAY, 2))
    assert s["history_length"] == "warn"
    assert "fail" not in s.values()


def test_jump_on_split_date_is_not_flagged(two_years_ago):
    ex = date(2026, 3, 2)
    bars = make_bars(two_years_ago, TODAY, split=(ex, 2.0), adjusted=False)
    assert statuses(check_prices(bars, TODAY, 2))["price_jumps"] == "warn"
    assert statuses(check_prices(bars, TODAY, 2, split_dates=[ex]))["price_jumps"] == "pass"


def test_no_data_fails():
    assert check_prices(pd.DataFrame(), TODAY, 2)[0].status == "fail"


# ── split adjustment ─────────────────────────────────────────
def test_adjust_for_splits_only_when_drop_is_visible(two_years_ago):
    ex = date(2026, 3, 2)
    raw = make_bars(two_years_ago, TODAY, split=(ex, 2.0), adjusted=False)
    adjusted, applied = adjust_for_splits(raw, [(ex, 2.0)])
    assert applied == [ex]
    clean = make_bars(two_years_ago, TODAY)
    pd.testing.assert_series_equal(adjusted["close"], clean["close"], check_names=False)
    again, applied2 = adjust_for_splits(adjusted, [(ex, 2.0)])   # already adjusted: untouched
    assert applied2 == [] and again["close"].equals(adjusted["close"])


# ── yfinance parsing ─────────────────────────────────────────
class FakeYfTicker:
    def __init__(self, symbol, fail=None):
        self.symbol, self.fail = symbol, fail

    def history(self, **kw):
        if self.fail:
            raise Exception(self.fail)
        assert kw["auto_adjust"] is False and kw["actions"] is True
        idx = pd.DatetimeIndex(["2026-12-16", "2026-12-17", "2026-12-18"]).tz_localize("America/New_York")
        return pd.DataFrame({"Open": [1, 2, 3], "High": [2, 3, 4], "Low": [0.5, 1.5, 2.5], "Close": [1.5, 2.5, 3.5],
                             "Adj Close": [1.4, 2.4, 3.5], "Volume": [10, 20, 30], "Dividends": [0, 0.1, 0],
                             "Stock Splits": [0, 0, 2.0]}, index=idx)


def test_yfinance_bars_and_actions():
    src = YFinanceSource(retries=0, pause=0, ticker_factory=FakeYfTicker)
    data = src.fetch(symbol_for_us("AAPL"), date(2026, 12, 16), TODAY)
    assert list(data.bars["date"]) == [date(2026, 12, 16), date(2026, 12, 17), date(2026, 12, 18)]
    assert list(data.bars["adj_close"]) == [1.4, 2.4, 3.5]
    acts = {(r.action, r.date): r.value for r in data.actions.itertuples()}
    assert acts == {("dividend", date(2026, 12, 17)): 0.1, ("split", date(2026, 12, 18)): 2.0}


def test_yfinance_errors():
    no_data = YFinanceSource(retries=0, pause=0, ticker_factory=lambda s: FakeYfTicker(s, "XYZ: No data found, symbol may be delisted"))
    assert no_data.fetch(symbol_for_us("XYZ"), TODAY, TODAY).bars.empty
    broken = YFinanceSource(retries=1, pause=0, ticker_factory=lambda s: FakeYfTicker(s, "Too Many Requests"))
    with pytest.raises(SourceError):
        broken.fetch(symbol_for_us("AAPL"), TODAY, TODAY)


# ── Fyers parsing and chunking ───────────────────────────────
class FakeFyersModel:
    def __init__(self, app_id, token, fail=False):
        self.requests, self.fail = [], fail

    def history(self, data):
        self.requests.append(data)
        if self.fail:
            return {"s": "error", "code": -16, "message": "token expired"}
        start = date.fromisoformat(data["range_from"])
        end = date.fromisoformat(data["range_to"])
        candles = []
        for d in pd.bdate_range(start, end):
            ts = int(datetime(d.year, d.month, d.day, 0, 0, tzinfo=IST).timestamp())
            candles.append([ts, 100, 101, 99, 100.5, 1000])
        return {"s": "ok", "candles": candles} if candles else {"s": "no_data", "candles": []}


def test_fyers_chunks_requests_and_parses_ist_dates(two_years_ago):
    holder = {}

    def factory(app_id, token):
        holder["m"] = FakeFyersModel(app_id, token)
        return holder["m"]

    src = FyersSource("APP-100", "tok", chunk_days=360, pause=0, retries=0, model_factory=factory)
    data = src.fetch(symbol_for_india("INFY"), two_years_ago, TODAY)
    reqs = holder["m"].requests
    assert len(reqs) == 3 and all(r["symbol"] == "NSE:INFY-EQ" and r["resolution"] == "D" for r in reqs)
    spans = [(date.fromisoformat(r["range_to"]) - date.fromisoformat(r["range_from"])).days for r in reqs]
    assert max(spans) <= 359
    assert data.bars["date"].iloc[0] >= two_years_ago and data.bars["date"].iloc[-1] == TODAY
    assert data.bars["date"].is_unique


def test_fyers_error_raises():
    src = FyersSource("APP-100", "tok", pause=0, retries=0, model_factory=lambda a, t: FakeFyersModel(a, t, fail=True))
    with pytest.raises(SourceError, match="token expired"):
        src.fetch(symbol_for_india("INFY"), TODAY - timedelta(days=5), TODAY)



class ScriptedTicker:
    """Yahoo stand-in: per ticker, what start/end and period='max' requests return."""
    def __init__(self, symbol, table, log):
        self.symbol, self.table, self.log = symbol, table, log

    def history(self, **kw):
        mode = "max" if kw.get("period") == "max" else "range"
        self.log.append((self.symbol, mode))
        first = self.table.get((self.symbol, mode))
        if first is None:
            raise Exception(f"{self.symbol}: No data found, symbol may be delisted")
        days = pd.bdate_range(first, TODAY)
        idx = pd.DatetimeIndex(days).tz_localize("Asia/Kolkata")
        return pd.DataFrame({"Open": 1.0, "High": 1.1, "Low": 0.9, "Close": 1.0, "Adj Close": 1.0, "Volume": 10,
                             "Dividends": 0.0, "Stock Splits": 0.0}, index=idx)


def scripted(table):
    log = []
    return YFinanceSource(retries=0, pause=0, ticker_factory=lambda s: ScriptedTicker(s, table, log)), log


def test_yahoo_short_range_retries_full_history(two_years_ago):
    src, log = scripted({("HDFCBANK.NS", "range"): "2026-11-13", ("HDFCBANK.NS", "max"): "2010-01-01"})
    data = src.fetch(symbol_for_india("HDFCBANK"), two_years_ago, TODAY)
    assert data.bars["date"].iloc[0] <= two_years_ago + timedelta(days=5)   # trimmed to the window
    assert log == [("HDFCBANK.NS", "range"), ("HDFCBANK.NS", "max")]


def test_yahoo_falls_back_to_bse_listing(two_years_ago):
    src, log = scripted({("SMALLCO.BO", "range"): "2020-01-01"})   # BSE-only stock
    data = src.fetch(symbol_for_india("SMALLCO"), two_years_ago, TODAY)
    assert len(data.bars) > 480 and ("SMALLCO.BO", "range") in log


def test_yahoo_full_series_needs_no_retry(two_years_ago):
    src, log = scripted({("TCS.NS", "range"): "2020-01-01"})
    src.fetch(symbol_for_india("TCS"), two_years_ago, TODAY)
    assert log == [("TCS.NS", "range")]
