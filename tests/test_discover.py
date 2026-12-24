"""Discover: NSE stock list, search, screener metrics/fundamentals/filters, watchlist and on-demand analysis."""

import time
from datetime import timedelta

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from backend.api.app import create_app
from backend.discover import screener, universe
from backend.discover.metrics import compute_metrics, rsi
from backend.discover.service import DiscoverService
from backend.discover.sources import RateLimited, parse_yahoo_info
from backend.models import Holding
from backend.pipeline.refresh import Refresher
from tests.conftest import TODAY, FakeSource, make_bars
from tests.fake_engine import FakeIndiaEngine

AUTH = ("me", "pw")
EQUITY_CSV = """SYMBOL,NAME OF COMPANY, SERIES, DATE OF LISTING, PAID UP VALUE, MARKET LOT, ISIN NUMBER, FACE VALUE
INFY,Infosys Limited,EQ,08-FEB-1995,5,1,INE009A01021,5
INFIBEAM,Infibeam Avenues Limited,EQ,04-APR-2016,1,1,INE483S01020,1
TATAPOWER,Tata Power Company Limited,EQ,01-JAN-1996,1,1,INE245A01021,1
SMEX,Smex Industries Limited,SM,01-JAN-2024,10,1000,INE000X01010,10
GSEC1,Some Bond,GS,01-JAN-2024,100,1,IN0020000000,100
"""
NIFTY500_CSV = """Company Name,Industry,Symbol,Series,ISIN Code
Infosys Ltd.,Information Technology,INFY,EQ,INE009A01021
Tata Power Co. Ltd.,Power,TATAPOWER,EQ,INE245A01021
"""


def fake_fetch(fail_nifty=False):
    def fetch(url):
        if "nifty500" in url:
            if fail_nifty:
                raise OSError("403")
            return NIFTY500_CSV
        return EQUITY_CSV
    return fetch


# ── stock list and search ────────────────────────────────────
def test_stock_list_merges_nse_files_and_skips_non_equity(db):
    out = universe.refresh_universe(db, fake_fetch())
    assert out["refreshed"] and out["stocks"] == 4 and out["nifty500"] == 2  # GS bond dropped, SME kept
    infy = db.universe_row("INFY")
    assert infy["name"] == "Infosys Limited" and infy["industry"] == "Information Technology" and infy["nifty500"]
    # Fresh list is not reloaded within a week
    assert universe.refresh_universe(db, fake_fetch())["refreshed"] is False


def test_stock_list_kept_when_nifty500_file_is_unreachable(db):
    universe.refresh_universe(db, fake_fetch())
    out = universe.refresh_universe(db, fake_fetch(fail_nifty=True), force=True)
    assert out["refreshed"] is False and out["nifty500"] == 2 and out["errors"]


def test_search_ranks_exact_then_prefix_then_name_and_falls_back_to_yahoo(db):
    universe.refresh_universe(db, fake_fetch())
    assert [r["symbol"] for r in universe.search(db, "infy", fallback=None)] == ["INFY"]
    assert [r["symbol"] for r in universe.search(db, "inf", fallback=None)] == ["INFY", "INFIBEAM"]
    assert [r["symbol"] for r in universe.search(db, "tata power", fallback=None)] == ["TATAPOWER"]
    called = []
    hits = universe.search(db, "zzz", fallback=lambda q: called.append(q) or [{"symbol": "ZZZ", "source": "yahoo"}])
    assert called == ["zzz"] and hits[0]["symbol"] == "ZZZ"


# ── metrics ──────────────────────────────────────────────────
def test_metrics_from_two_years_of_prices(two_years_ago):
    bars = make_bars(two_years_ago, TODAY, drift=0.001)
    m = compute_metrics(bars)
    assert m["price"] == round(bars["close"].iloc[-1], 2) and m["bars"] == len(bars)
    expected_6m = (bars["adj_close"].iloc[-1] / bars["adj_close"].iloc[-127] - 1) * 100
    assert m["ret_6m"] == pytest.approx(expected_6m, abs=0.01)
    assert 0 <= m["rsi14"] <= 100 and m["above_sma200"] in (True, False)
    assert m["pct_from_52w_high"] <= 0 <= m["pct_above_52w_low"]
    assert m["avg_value_20d_cr"] == pytest.approx((bars["close"] * bars["volume"]).tail(20).mean() / 1e7, rel=1e-3)


def test_metrics_need_enough_history():
    bars = make_bars(TODAY - timedelta(days=90), TODAY)
    m = compute_metrics(bars)
    assert m["sma200"] is None and m["above_sma200"] is None and m["ret_1y"] is None and m["high_52w"] is None
    assert m["ret_1m"] is not None
    assert compute_metrics(pd.DataFrame()) == {}


def test_rsi_extremes():
    up = pd.Series(range(1, 40), dtype=float)
    assert rsi(up) == 100.0
    assert rsi(pd.Series([1.0, 2.0])) is None


# ── fundamentals ─────────────────────────────────────────────
def test_yahoo_fields_are_converted_to_screener_units():
    f = parse_yahoo_info({"marketCap": 6.5e12, "trailingPE": 24.5, "priceToBook": 7.1, "returnOnEquity": 0.312,
                          "debtToEquity": 9.5, "revenueGrowth": 0.081, "earningsGrowth": -0.02, "profitMargins": 0.17,
                          "trailingAnnualDividendRate": 46, "currentPrice": 1600, "sector": "Technology"})
    assert f["market_cap_cr"] == 650000 and f["roe"] == 31.2 and f["de"] == 0.095 and f["rev_growth"] == 8.1
    assert f["eps_growth"] == -2.0 and f["div_yield"] == 2.88 and f["sector"] == "Technology"
    assert parse_yahoo_info({"trailingPE": -5}).get("pe") is None
    assert parse_yahoo_info({}) == {}


# ── screener ─────────────────────────────────────────────────
def frame():
    rows = []
    for i in range(300):
        rows.append({"symbol": f"S{i:03d}", "name": f"Stock {i}", "nifty500": True})
    snap = []
    for i in range(300):
        snap.append({"symbol": f"S{i:03d}", "prices_at": None, "fundamentals_at": None,
                     "metrics": {"price": 100 + i, "ret_6m": i / 10, "rsi14": 40 + i % 40, "above_sma200": i % 2 == 0,
                                 "above_sma50": True, "golden_cross": True, "pct_from_52w_high": -(i % 30)},
                     "fundamentals": {"market_cap_cr": 300000 - i * 1000, "roe": i % 40, "de": (i % 10) / 10,
                                      "pe": 10 + i % 50, "rev_growth": i % 25, "eps_growth": i % 30, "profit_margin": 12}
                     if i != 5 else {}})
    return screener.build_frame(rows, snap, held={"IN:S001"}, watched={"IN:S002"})


def test_size_categories_follow_market_cap_rank():
    df = frame()
    cat = dict(zip(df["symbol"], df["cap_category"]))
    # S005 has no market cap, so S100 is the 100th largest
    assert cat["S000"] == "Large" and cat["S100"] == "Large" and cat["S101"] == "Mid" and cat["S251"] == "Small"
    assert cat["S005"] is None
    assert df.set_index("symbol").loc["S001", "held"] and df.set_index("symbol").loc["S002", "watchlist"]


def test_screen_filters_counts_missing_data_and_sorts():
    df = frame()
    out = screener.run_screen(df, [{"field": "roe", "op": ">=", "value": 30}, {"field": "above_sma200", "op": "is", "value": True}],
                              sort="roe", limit=500)
    assert out["total"] == 300 and out["matched"] == len(out["rows"]) > 0
    assert all(r["roe"] >= 30 and r["above_sma200"] is True for r in out["rows"])
    assert out["missing_data"] == 1  # S005 has no fundamentals
    assert [r["roe"] for r in out["rows"]] == sorted((r["roe"] for r in out["rows"]), reverse=True)
    mid = screener.run_screen(df, [{"field": "cap_category", "op": "in", "value": ["Mid"]}], limit=500)
    assert mid["matched"] == 150
    rng = screener.run_screen(df, [{"field": "rsi14", "op": "between", "value": [50, 60]}], limit=500)
    assert all(50 <= r["rsi14"] <= 60 for r in rng["rows"])
    with pytest.raises(ValueError):
        screener.run_screen(df, [{"field": "nope", "op": ">", "value": 1}])


def test_quick_score_needs_half_the_inputs():
    assert screener.quick_score({"roe": 25}) is None
    strong = {"above_sma200": True, "above_sma50": True, "golden_cross": True, "ret_6m": 30, "rsi14": 60,
              "pct_from_52w_high": -3, "roe": 25, "de": 0.1, "rev_growth": 20, "eps_growth": 20, "pe": 18, "profit_margin": 20}
    weak = {**strong, "above_sma200": False, "above_sma50": False, "golden_cross": False, "ret_6m": -20, "rsi14": 25,
            "pct_from_52w_high": -40, "roe": 3, "de": 3, "rev_growth": -5, "eps_growth": -10, "pe": 90, "profit_margin": 1}
    assert screener.quick_score(strong) == 100 and screener.quick_score(weak) == 0


def test_every_preset_runs():
    df = frame()
    for p in screener.PRESETS:
        screener.run_screen(df, p["conditions"], p.get("sort"), p.get("ascending", False))


# ── service ──────────────────────────────────────────────────
class FakeYahoo:
    def __init__(self, two_years_ago, missing_ns=(), rate_limit_times=0):
        self.bars = make_bars(two_years_ago, TODAY)
        self.missing_ns = set(missing_ns)
        self.rate_limit_times = rate_limit_times
        self.downloads, self.info_calls = [], []

    def download(self, tickers):
        self.downloads.append(list(tickers))
        return {t: self.bars for t in tickers if not (t.endswith(".NS") and t[:-3] in self.missing_ns)}

    def fundamentals(self, ticker):
        self.info_calls.append(ticker)
        if self.rate_limit_times > 0:
            self.rate_limit_times -= 1
            raise RateLimited("Too Many Requests")
        return {"market_cap_cr": 100000, "roe": 20, "de": 0.2, "pe": 25}


def service(db, settings, yahoo):
    return DiscoverService(db, settings, fetch_text=fake_fetch(), download_prices=yahoo.download,
                           fetch_fundamentals=yahoo.fundamentals, yahoo_search=None, fundamentals_pause=0,
                           sleep=lambda s: None)


def test_update_loads_prices_then_fundamentals_with_bse_fallback(db, settings, two_years_ago):
    yahoo = FakeYahoo(two_years_ago, missing_ns={"TATAPOWER"})
    svc = service(db, settings, yahoo)
    db.add_watch("IN:INFIBEAM")
    out = svc.run("all")
    assert out["status"] == "ok" and out["prices"] == {"loaded": 3, "of": 3}  # Nifty 500 (2) + watchlist (1)
    assert yahoo.downloads[1] == ["TATAPOWER.BO"]
    rows = {r["symbol"]: r for r in db.screener_rows()}
    assert rows["TATAPOWER"]["metrics"]["ticker"] == "TATAPOWER.BO" and "TATAPOWER.BO" in yahoo.info_calls
    assert out["fundamentals"]["loaded"] == 3
    # Fundamentals are weekly: a second run fetches none
    yahoo.info_calls.clear()
    assert svc.run("all")["fundamentals"]["due"] == 0 and yahoo.info_calls == []
    res = svc.screen([{"field": "roe", "op": ">=", "value": 15}])
    assert res["matched"] == 3 and {r["symbol"] for r in res["rows"]} == {"INFY", "TATAPOWER", "INFIBEAM"}
    st = svc.status()
    assert st["with_prices"] == 3 and st["with_fundamentals"] == 3 and not st["running"]


def test_rate_limit_waits_once_then_stops(db, settings, two_years_ago):
    yahoo = FakeYahoo(two_years_ago, rate_limit_times=3)
    out = service(db, settings, yahoo).run("all")
    assert out["fundamentals"]["loaded"] == 0 and len(yahoo.info_calls) == 2  # tried, waited, tried again, stopped


def test_holdings_are_in_scope(db, settings, two_years_ago):
    from backend.ingest.symbol_master import register_holdings

    h = [Holding(market="IN", symbol="ZEEL", quantity=10, avg_cost=100, currency="INR", source="zerodha", exchange="NSE")]
    register_holdings(db, h)
    db.replace_positions("zerodha", h)
    svc = service(db, settings, FakeYahoo(two_years_ago))
    universe.refresh_universe(db, fake_fetch())
    assert "ZEEL" in {r["symbol"] for r in svc.universe_rows()}


# ── API ──────────────────────────────────────────────────────
@pytest.fixture
def client(db, settings, two_years_ago):
    series = {"IN:TATAPOWER": make_bars(two_years_ago, TODAY), "IN:INFY": make_bars(two_years_ago, TODAY)}
    refresher = Refresher(db, settings, source_provider=lambda: (lambda info: [FakeSource("yfinance", series)]),
                          actions_source=FakeSource("yf"), metadata_fetch=None, today=lambda: TODAY)
    yahoo = FakeYahoo(two_years_ago)
    app = create_app(settings, db, refresher, start_scheduler=False, india_engine=FakeIndiaEngine(),
                     discover=service(db, settings, yahoo))
    with TestClient(app) as c:
        yield c


def wait_job(client, sym):
    for _ in range(200):
        s = client.get(f"/api/stocks/{sym}", auth=AUTH).json()
        if (s.get("job") or {}).get("state") != "running":
            return s
        time.sleep(0.05)
    raise AssertionError("job did not finish")


def test_search_and_watchlist_api(client):
    hits = client.get("/api/search?q=tata", auth=AUTH).json()["results"]
    assert hits[0]["symbol"] == "TATAPOWER" and hits[0]["nifty500"] and not hits[0]["watchlist"]
    assert client.post("/api/watchlist", auth=AUTH, json={"symbol": "tatapower"}).json()["watchlist"] is True
    wl = client.get("/api/watchlist", auth=AUTH).json()["watchlist"]
    assert [w["symbol_id"] for w in wl] == ["IN:TATAPOWER"] and wl[0]["name"] == "Tata Power Company Limited"
    assert client.post("/api/watchlist", auth=AUTH, json={"symbol": "../etc"}).status_code == 400
    assert client.delete("/api/watchlist/IN:TATAPOWER", auth=AUTH).status_code == 200
    assert client.delete("/api/watchlist/IN:TATAPOWER", auth=AUTH).status_code == 404


def test_analyse_a_stock_not_held(client):
    r = client.post("/api/stocks/TATAPOWER/analyse", auth=AUTH)
    assert r.status_code == 200 and r.json()["job"]["state"] == "running"
    s = wait_job(client, "TATAPOWER")
    assert s["job"]["state"] == "done" and s["analysis"]["views"]["medium"]["view"]
    assert client.get("/api/analysis/IN:TATAPOWER", auth=AUTH).status_code == 200
    # A stock with no prices anywhere fails cleanly
    client.post("/api/stocks/NOPRICE/analyse", auth=AUTH)
    s = wait_job(client, "NOPRICE")
    assert s["job"]["state"] == "failed" and "No prices" in s["job"]["message"]


def test_ai_debate_needs_a_key(client):
    assert client.post("/api/stocks/INFY/analyse?deep=true", auth=AUTH).status_code == 400


def test_screener_api(client):
    meta = client.get("/api/discover/fields", auth=AUTH).json()
    assert {"roe", "cap_category", "quick_score"} <= {f["key"] for f in meta["fields"]} and meta["presets"]
    assert client.post("/api/discover/screen", auth=AUTH, json={"conditions": []}).json()["total"] == 0
    assert client.post("/api/discover/refresh?kind=all", auth=AUTH).json()["started"]
    for _ in range(200):
        st = client.get("/api/discover/status", auth=AUTH).json()
        if not st["running"]:
            break
        time.sleep(0.05)
    assert st["with_prices"] == 2 and st["last_job"]["status"] == "ok"
    res = client.post("/api/discover/screen", auth=AUTH, json={"conditions": [{"field": "pe", "op": "<=", "value": 30}]}).json()
    assert res["matched"] == 2
    bad = client.post("/api/discover/screen", auth=AUTH, json={"conditions": [{"field": "x", "op": ">", "value": 1}]})
    assert bad.status_code == 400
    stock = client.get("/api/stocks/INFY", auth=AUTH).json()
    assert stock["screener"]["roe"] == 20 and stock["universe"]["nifty500"]
