from datetime import date, datetime

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from backend.api.app import create_app
from backend.market.strip import DEFAULT_ITEMS, TROY_OUNCE_G, MarketStrip, last_two, market_status, parse_nse_indices
from backend.models import IST
from backend.pipeline.refresh import Refresher
from tests.fake_engine import FakeIndiaEngine

NSE = {"timestamp": "24-Dec-2026 15:30:00", "data": [
    {"key": "BROAD MARKET INDICES", "index": "NIFTY 50", "last": "24,310.55", "variation": 110.45, "percentChange": 0.46,
     "previousClose": 24200.10},
    {"index": "NIFTY 100", "last": 25000.0, "variation": -50.0},  # no previousClose: worked out from the change
    {"index": "NIFTY BANK", "last": 52000.0, "previousClose": 52000.0},
    {"index": "NIFTY MIDCAP 100", "last": 56000.0, "previousClose": 55000.0},
    {"index": "INDIA VIX", "last": 13.25, "previousClose": 14.0},
    {"index": "BROKEN", "last": None},
]}


def bars(*closes):
    return pd.DataFrame({"date": [date(2026, 12, 21 + i) for i in range(len(closes))], "close": list(closes)})


YAHOO = {"^BSESN": bars(80000.0, 80800.0), "INR=X": bars(85.0, 85.5), "GC=F": bars(2600.0, 2650.0),
         "SI=F": bars(30.0, 31.0), "BZ=F": bars(72.0, 70.0), "CL=F": bars(68.0, 68.0),
         "^NSEI": bars(24100.0, 24150.0)}


class Fetchers:
    def __init__(self, nse=NSE, yahoo=YAHOO, nse_error=None, yahoo_error=None):
        self.nse, self.yahoo, self.nse_error, self.yahoo_error = nse, yahoo, nse_error, yahoo_error
        self.nse_calls, self.yahoo_calls = 0, []

    def fetch_nse(self):
        self.nse_calls += 1
        if self.nse_error:
            raise self.nse_error
        return self.nse

    def fetch_yahoo(self, tickers):
        self.yahoo_calls.append(tickers)
        if self.yahoo_error:
            raise self.yahoo_error
        return {t: self.yahoo[t] for t in tickers if t in self.yahoo}


OPEN_NOW = datetime(2026, 12, 24, 11, 0, tzinfo=IST)  # a Thursday, during NSE hours (NSE stamp is the same day)
CLOSED_NOW = datetime(2026, 12, 24, 16, 0, tzinfo=IST)


def strip(f, now=OPEN_NOW, **kw):
    return MarketStrip(nse_fetch=f.fetch_nse, yahoo_fetch=f.fetch_yahoo, now=lambda: now, **kw)


def by_id(data):
    return {q["id"]: q for q in data["items"]}


def test_parse_nse_indices():
    out, stamp = parse_nse_indices(NSE)
    assert stamp == "24-Dec-2026 15:30:00" and "BROKEN" not in out
    assert out["NIFTY 50"]["last"] == 24310.55 and out["NIFTY 50"]["prev"] == 24200.10
    assert out["NIFTY 100"]["prev"] == 25050.0
    assert parse_nse_indices({"oops": 1}) == ({}, None)


def test_last_two():
    assert last_two(bars(1.0, 2.0, float("nan"))) == (2.0, 1.0, date(2026, 12, 22))
    assert last_two(None) == (None, None, None) and last_two(bars(5.0))[:2] == (5.0, None)


def test_quotes_from_nse_and_yahoo_with_rupee_conversion():
    f = Fetchers()
    q = by_id(strip(f).get())
    assert [i["label"] for i in strip(f).get()["items"]] == [i["label"] for i in DEFAULT_ITEMS]
    assert q["nifty50"]["source"] == "NSE" and q["nifty50"]["change_pct"] == pytest.approx(110.45 / 24200.10 * 100)
    assert q["vix"]["value"] == 13.25 and q["vix"]["change"] == pytest.approx(-0.75)
    assert q["sensex"]["source"] == "Yahoo Finance" and q["sensex"]["change_pct"] == pytest.approx(1.0)
    # Yahoo isn't asked for indices NSE already gave
    asked = set(f.yahoo_calls[0])
    assert "^NSEI" not in asked and {"INR=X", "GC=F", "^BSESN"} <= asked
    gold = q["gold"]
    assert gold["value"] == pytest.approx(2650 * 85.5 * 10 / TROY_OUNCE_G)
    assert gold["prev"] == pytest.approx(2600 * 85.0 * 10 / TROY_OUNCE_G)  # yesterday's dollar price at yesterday's rate
    assert gold["unit"] == "₹ per 10 g" and "excludes import duty" in gold["note"] and gold["usd"] == 2650
    assert q["silver"]["value"] == pytest.approx(31 * 85.5 * 1000 / TROY_OUNCE_G)
    crude = q["crude"]  # dollar price flat, rupee weaker: the rupee price still rises
    assert crude["value"] == pytest.approx(68 * 85.5) and crude["change_pct"] == pytest.approx((85.5 / 85 - 1) * 100)
    assert q["usdinr"]["value"] == 85.5 and q["usdinr"]["prefix"] == "₹"


def test_falls_back_to_yahoo_when_nse_fails():
    f = Fetchers(nse_error=RuntimeError("403 Forbidden"))
    data = strip(f).get()
    q = by_id(data)
    assert q["nifty50"]["source"] == "Yahoo Finance" and q["nifty50"]["value"] == 24150.0
    assert q["midcap"]["value"] is None  # NSE-only item: shown as "–"
    assert "^NSEI" in f.yahoo_calls[0] and "NSE indices unavailable" in data["errors"][0]


def test_dollars_when_rupee_rate_missing():
    y = {k: v for k, v in YAHOO.items() if k != "INR=X"}
    gold = by_id(strip(Fetchers(yahoo=y)).get())["gold"]
    assert gold["prefix"] == "$" and gold["value"] == 2650 and "shown in dollars" in gold["note"]


def test_yahoo_down_leaves_blanks_not_errors():
    data = strip(Fetchers(yahoo_error=RuntimeError("rate limited"))).get()
    q = by_id(data)
    assert q["nifty50"]["value"] == 24310.55 and q["gold"]["value"] is None and q["gold"]["change_pct"] is None
    assert any("Yahoo prices unavailable" in e for e in data["errors"])


def test_cache_respects_ttl_while_open():
    now = [0.0]
    f = Fetchers()
    s = strip(f, ttl_seconds=60, clock=lambda: now[0])
    data = s.get(); s.get()
    assert f.nse_calls == 1 and data["market"] == {"open": True, "label": "Live", "nse_time": "24-Dec-2026 15:30:00"}
    assert s.refresh_for(data) == 60
    now[0] = 61
    s.get()
    assert f.nse_calls == 2


def test_slower_refresh_when_closed():
    now = [0.0]
    f = Fetchers()
    s = strip(f, now=CLOSED_NOW, ttl_seconds=60, clock=lambda: now[0])
    data = s.get()
    assert data["market"]["open"] is False and data["market"]["label"] == "Closed" and s.refresh_for(data) == 300
    now[0] = 200
    s.get()
    assert f.nse_calls == 1  # still fresh: closed market refreshes every 5 minutes
    now[0] = 301
    s.get()
    assert f.nse_calls == 2


@pytest.mark.parametrize("stamp, now, is_open", [
    ("24-Dec-2026 11:00:00", datetime(2026, 12, 24, 11, 1, tzinfo=IST), True),
    ("24-Dec-2026 09:15", datetime(2026, 12, 24, 9, 15, tzinfo=IST), True),
    ("23-Dec-2026 15:30:00", datetime(2026, 12, 24, 11, 0, tzinfo=IST), False),   # NSE didn't trade today: a holiday
    ("24-Dec-2026 15:30:00", datetime(2026, 12, 24, 15, 30, tzinfo=IST), False),  # 15:30 is the close
    ("24-Dec-2026 09:00:00", datetime(2026, 12, 24, 9, 10, tzinfo=IST), False),   # before 09:15
    ("26-Dec-2026 11:00:00", datetime(2026, 12, 26, 11, 0, tzinfo=IST), False),   # Saturday
    (None, datetime(2026, 12, 24, 12, 0, tzinfo=IST), True),                      # NSE unreachable: go by the clock
])
def test_market_status(stamp, now, is_open):
    assert market_status(stamp, now)["open"] is is_open


def test_from_config_items_and_settings_file(settings):
    s = MarketStrip.from_config({"refresh_seconds": 60, "items": [{"label": "Nifty IT", "nse": "NIFTY IT"}, {"bad": 1}]})
    assert s.ttl == 60 and [i["label"] for i in s.items] == ["Nifty IT"]
    real = MarketStrip.from_config(settings.yaml_config().get("market_strip"))
    labels = [i["label"] for i in real.items]
    assert labels[:3] == ["Nifty 50", "Nifty 100", "Bank Nifty"] and {"India VIX", "USD/INR", "Gold", "Silver", "Brent", "Crude WTI"} <= set(labels)
    f = Fetchers()
    real._nse, real._yahoo = f.fetch_nse, f.fetch_yahoo
    q = by_id(real.get())
    assert q["nifty_50"]["value"] == 24310.55 and q["gold"]["decimals"] == 0  # ids come from labels


def test_api(db, settings):
    f = Fetchers()
    r = Refresher(db, settings, source_provider=lambda: (lambda info: []), metadata_fetch=None)
    app = create_app(settings, db, r, zerodha_factory=lambda s, d: None, start_scheduler=False,
                     india_engine=FakeIndiaEngine(), market=strip(f, ttl_seconds=90))
    with TestClient(app) as c:
        assert c.get("/api/market", auth=("me", "nope")).status_code == 401
        data = c.get("/api/market", auth=("me", "pw")).json()
        assert data["refresh_seconds"] == 90 and len(data["items"]) == len(DEFAULT_ITEMS) and data["market"]["open"] is True
        assert by_id(data)["banknifty"]["change_pct"] == 0
