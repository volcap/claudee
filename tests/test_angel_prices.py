import json
from datetime import date, datetime, timedelta, timezone

import pandas as pd
import pytest

from backend.data.angel_prices import STATUS_KEY, AngelSource, ScripMaster, parse_scrip_master
from backend.data.prices import SourceError
from backend.ingest import angelone
from backend.ingest.angelone import BASE, CANDLES, AngelOneClient
from backend.ingest.symbol_master import register_holdings
from backend.models import Holding, SymbolInfo
from backend.pipeline.refresh import Refresher, _big_jump, angel_mode, default_source_provider
from tests.conftest import TODAY, FakeSource, make_bars

SCRIPS = [
    {"token": "2885", "symbol": "RELIANCE-EQ", "name": "RELIANCE", "expiry": "", "instrumenttype": "", "exch_seg": "NSE"},
    {"token": "1594", "symbol": "INFY-EQ", "name": "INFY", "expiry": "", "instrumenttype": "", "exch_seg": "NSE"},
    {"token": "4321", "symbol": "XYZ-BE", "name": "XYZ", "expiry": "", "instrumenttype": "", "exch_seg": "NSE"},
    {"token": "500325", "symbol": "RELIANCE", "name": "RELIANCE", "expiry": "", "instrumenttype": "", "exch_seg": "BSE"},
    {"token": "35001", "symbol": "RELIANCE26DECFUT", "name": "RELIANCE", "expiry": "30DEC2026",
     "instrumenttype": "FUTSTK", "exch_seg": "NFO"},
    {"token": "99926000", "symbol": "Nifty 50", "name": "NIFTY", "expiry": "", "instrumenttype": "AMXIDX", "exch_seg": "NSE"},
] + [{"token": str(10000 + i), "symbol": f"S{i}-EQ", "name": f"S{i}", "instrumenttype": "", "exch_seg": "NSE"}
     for i in range(600)]
SCRIP_TEXT = json.dumps(SCRIPS)


def info(sym, series=None):
    return SymbolInfo(symbol_id=f"IN:{sym}", market="IN", symbol=sym, currency="INR", exchange="NSE", series=series)


def test_parse_scrip_master_keeps_only_nse_cash():
    toks = parse_scrip_master(SCRIP_TEXT + "{not json}")
    assert toks["RELIANCE-EQ"] == "2885" and toks["XYZ-BE"] == "4321"
    assert "RELIANCE" not in toks and "RELIANCE26DECFUT" not in toks and "NIFTY 50" not in toks


def test_scrip_master_caches_weekly_and_falls_back(tmp_path):
    calls = []
    now = [datetime(2026, 12, 24, tzinfo=timezone.utc)]

    def dl(url):
        calls.append(url)
        return SCRIP_TEXT

    sm = ScripMaster(tmp_path, download=dl, now=lambda: now[0])
    assert sm.lookup(info("INFY")) == "1594" and len(calls) == 1
    assert ScripMaster(tmp_path, download=dl, now=lambda: now[0]).lookup(info("RELIANCE")) == "2885"
    assert len(calls) == 1  # fresh cache, no download
    now[0] += timedelta(days=8)

    def broken(url):
        raise OSError("offline")

    stale = ScripMaster(tmp_path, download=broken, now=lambda: now[0])
    assert stale.lookup(info("INFY")) == "1594" and "could not be downloaded" in stale.error
    tiny = ScripMaster(tmp_path / "new", download=lambda url: json.dumps(SCRIPS[:3]), now=lambda: now[0])
    assert tiny.lookup(info("INFY")) is None and "only 3 NSE rows" in tiny.error


def test_lookup_prefers_series_then_eq(tmp_path):
    sm = ScripMaster(tmp_path, download=lambda u: SCRIP_TEXT)
    assert sm.lookup(info("XYZ", "BE")) == "4321"
    assert sm.lookup(info("XYZ")) == "4321"  # only a BE listing exists
    assert sm.lookup(info("NOPE")) is None


class FakeClient:
    """Answers candle calls from a series; can be told to refuse or rate-limit."""

    def __init__(self, series=None, answers=None, connected=True):
        self.series, self.answers, self.calls, self.connected = series, list(answers or []), [], connected

    def can_fetch(self):
        return self.connected

    def candles(self, token, start, end):
        self.calls.append((token, start, end))
        if self.answers:
            a = self.answers.pop(0)
            if isinstance(a, Exception):
                raise a
            return a
        s, e = date.fromisoformat(start[:10]), date.fromisoformat(end[:10])
        rows = [[f"{r.date.isoformat()}T00:00:00+05:30", r.open, r.high, r.low, r.close, int(r.volume)]
                for r in self.series.itertuples() if s <= r.date <= e]
        return {"status": True, "message": "SUCCESS", "data": rows}


def source(tmp_path, client, **kw):
    return AngelSource(client, ScripMaster(tmp_path, download=lambda u: SCRIP_TEXT), sleep=lambda s: None, **kw)


def test_fetch_chunks_and_parses(tmp_path, two_years_ago):
    bars = make_bars(two_years_ago, TODAY)
    c = FakeClient(bars)
    src = source(tmp_path, c)
    data = src.fetch(info("INFY"), two_years_ago, TODAY)
    assert len(c.calls) == 2 and all(tok == "1594" for tok, _, _ in c.calls)  # ~2 years in 400-day windows
    assert c.calls[0][1].endswith("09:00") and c.calls[0][2].endswith("15:30")
    assert len(data.bars) == len(bars) and data.source == "angelone"
    assert list(data.bars.columns) == ["date", "open", "high", "low", "close", "adj_close", "volume"]
    assert data.bars["date"].iloc[0] == bars["date"].iloc[0] and data.bars["close"].iloc[-1] == pytest.approx(bars["close"].iloc[-1])
    assert src.summary()["state"] == "ok" and src.summary()["stocks"] == 1


def test_unknown_symbol_is_a_source_error(tmp_path):
    with pytest.raises(SourceError, match="not in Angel One"):
        source(tmp_path, FakeClient()).fetch(info("NOPE"), TODAY - timedelta(days=5), TODAY)


def test_invalid_api_key_turns_source_off(tmp_path):
    src = source(tmp_path, FakeClient(answers=[{"status": False, "message": "Invalid API Key", "errorcode": "AG8004"}]))
    with pytest.raises(SourceError, match="AG8004"):
        src.fetch(info("INFY"), TODAY - timedelta(days=5), TODAY)
    assert not src.supports(info("INFY")) and "AG8004" in src.summary()["detail"] and src.summary()["state"] == "off"


def test_rate_limit_waits_then_gives_up_and_turns_off_after_three(tmp_path):
    limited = {"status": False, "message": "HTTP 403: Access denied because of exceeding access rate", "http_status": 403}
    waits = []
    c = FakeClient(answers=[limited] * 9)
    src = AngelSource(c, ScripMaster(tmp_path, download=lambda u: SCRIP_TEXT), sleep=waits.append, rate_waits=(2.0, 5.0))
    for n in range(3):
        assert src.supports(info("INFY"))
        with pytest.raises(SourceError, match="rate-limited"):
            src.fetch(info("INFY"), TODAY - timedelta(days=5), TODAY)
    assert waits.count(2.0) == 3 and waits.count(5.0) == 3 and len(c.calls) == 9
    assert not src.supports(info("INFY")) and "too many requests" in src.off_reason


def test_rate_limit_once_then_success_resets(tmp_path, two_years_ago):
    bars = make_bars(TODAY - timedelta(days=30), TODAY)
    c = FakeClient(bars, answers=[{"status": False, "errorcode": "AB1021", "message": "Too many requests"}])
    src = source(tmp_path, c)
    assert len(src.fetch(info("INFY"), TODAY - timedelta(days=30), TODAY).bars) == len(bars)
    assert src._rate_streak == 0 and src.off_reason is None


def test_login_needed_turns_off(tmp_path):
    src = source(tmp_path, FakeClient(answers=[PermissionError("Angel One login needed: enter today's TOTP code")]))
    with pytest.raises(SourceError):
        src.fetch(info("INFY"), TODAY - timedelta(days=5), TODAY)
    assert src.off_reason.startswith("Angel One login needed")


def test_not_connected_is_skipped_quietly(tmp_path):
    assert not source(tmp_path, FakeClient(connected=False)).supports(info("INFY"))


def test_client_candles_posts_to_allowed_address(db):
    sent = []

    def post(url, headers, body):
        sent.append((url, headers, body))
        return {"status": True, "data": []} if url.endswith(CANDLES) else {"status": True, "data": {"jwtToken": "j"}}

    c = AngelOneClient("key", "A1", "1111", db, totp_secret="GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", public_ip="1.1.1.1", post=post)
    c.candles("1594", "2026-01-01 09:00", "2026-02-01 15:30")
    url, headers, body = sent[-1]
    assert url == BASE + CANDLES and headers["Authorization"] == "Bearer j"
    assert body == {"exchange": "NSE", "symboltoken": "1594", "interval": "ONE_DAY",
                    "fromdate": "2026-01-01 09:00", "todate": "2026-02-01 15:30"}


def test_default_post_reads_plain_text_403(monkeypatch):
    import httpx

    class R:
        status_code = 403
        text = "Access denied because of exceeding access rate"

        def json(self):
            raise ValueError

    monkeypatch.setattr(httpx, "request", lambda *a, **k: R())
    out = angelone._default_post(BASE + CANDLES, {}, {})
    assert out["status"] is False and out["http_status"] == 403 and "exceeding access rate" in out["message"]


def test_default_provider_order_yahoo_first_angel_backup(settings, db, monkeypatch):
    c = AngelOneClient("key", "A1", "1111", db, public_ip="1.1.1.1", post=lambda *a: {})
    provide = default_source_provider(settings, db, c)
    assert [s.name for s in provide(info("INFY"))] == ["yfinance", "angelone"]
    assert [s.name for s in provide(SymbolInfo("US:AAPL", "US", "AAPL", "USD"))] == ["yfinance"]
    assert [s.name for s in default_source_provider(settings, db)(info("INFY"))] == ["yfinance"]
    base = settings.yaml_config()
    for mode, expected in (("first", ["angelone", "yfinance"]), ("off", ["yfinance"]), (False, ["yfinance"]),
                           ("fallback", ["yfinance", "angelone"])):
        cfg = {**base, "prices": {**base.get("prices", {}), "angel_prices": mode}}
        monkeypatch.setattr(type(settings), "yaml_config", lambda self, cfg=cfg: cfg)
        assert [s.name for s in default_source_provider(settings, db, c)(info("INFY"))] == expected, mode


def test_angel_mode_values():
    assert angel_mode({}) == "fallback" and angel_mode({"angel_prices": True}) == "fallback"
    assert angel_mode({"angel_prices": "FIRST"}) == "first" and angel_mode({"angel_prices": "off"}) == "off"


# ── in a refresh ─────────────────────────────────────────────
def seed(db):
    hs = [Holding("IN", "INFY", 10, 1400.0, "INR", "angelone", "NSE")]
    register_holdings(db, hs)
    db.replace_positions("angelone", hs)


def refresher(db, settings, angel, yf, actions=None, today=TODAY):
    def provide(info):
        return [angel, yf]

    provide.angel = angel
    return Refresher(db, settings, source_provider=lambda: provide, actions_source=actions or FakeSource("yf-actions"),
                     metadata_fetch=None, today=lambda: today)


def test_refresh_uses_angel_and_records_status(db, settings, tmp_path, two_years_ago):
    seed(db)
    bars = make_bars(two_years_ago, TODAY)
    yf = FakeSource("yfinance", {"IN:INFY": bars})
    _, summary = refresher(db, settings, source(tmp_path, FakeClient(bars)), yf).run("IN", ai=False)
    assert summary.sources == {"IN:INFY": "angelone"} and yf.calls == []
    assert "Angel One prices: 1 stocks" in summary.holdings_source_notes
    st = db.get_meta(STATUS_KEY)
    assert st["state"] == "ok" and st["stocks"] == 1


def test_refresh_falls_back_to_yahoo_on_ag8004(db, settings, tmp_path, two_years_ago):
    seed(db)
    bars = make_bars(two_years_ago, TODAY)
    angel = source(tmp_path, FakeClient(answers=[{"status": False, "message": "Invalid API Key", "errorcode": "AG8004"}]))
    _, summary = refresher(db, settings, angel, FakeSource("yfinance", {"IN:INFY": bars})).run("IN", ai=False)
    assert summary.sources == {"IN:INFY": "yfinance"} and summary.failed == []
    assert any("AG8004" in n for n in summary.holdings_source_notes)
    assert db.get_meta(STATUS_KEY)["state"] == "off"


def test_angel_fills_in_when_yahoo_fails(db, settings, tmp_path, two_years_ago):
    seed(db)
    bars = make_bars(two_years_ago, TODAY)
    yf = FakeSource("yfinance", fail=True)
    angel = source(tmp_path, FakeClient(bars))

    def provide(info):
        return [yf, angel]  # the default order

    provide.angel = angel
    r = Refresher(db, settings, source_provider=lambda: provide, actions_source=FakeSource("yf-actions"),
                  metadata_fetch=None, today=lambda: TODAY)
    _, summary = r.run("IN", ai=False)
    assert summary.sources == {"IN:INFY": "angelone"} and len(yf.calls) == 1
    assert db.get_meta(STATUS_KEY)["stocks"] == 1


def test_angel_unused_when_yahoo_works(db, settings, tmp_path, two_years_ago):
    seed(db)
    bars = make_bars(two_years_ago, TODAY)
    c = FakeClient(bars)
    angel = source(tmp_path, c)

    def provide(info):
        return [FakeSource("yfinance", {"IN:INFY": bars}), angel]

    provide.angel = angel
    Refresher(db, settings, source_provider=lambda: provide, metadata_fetch=None, today=lambda: TODAY).run("IN", ai=False)
    assert c.calls == [] and db.get_meta(STATUS_KEY) is None
    assert not (tmp_path / "angel" / "nse_tokens.json").exists()  # instrument list not even downloaded


def test_new_split_in_unadjusted_data_triggers_full_reload(db, settings, tmp_path, two_years_ago):
    seed(db)
    ex = TODAY - timedelta(days=3)
    raw = make_bars(two_years_ago, TODAY, split=(ex, 2.0), adjusted=False)  # Angel serves raw prices
    c = FakeClient(raw)
    week_ago = TODAY - timedelta(days=7)
    refresher(db, settings, source(tmp_path, c), FakeSource("yfinance"), today=week_ago).run("IN", ai=False)
    acts = FakeSource("yf-actions", series={"IN:INFY": raw},
                      actions={"IN:INFY": pd.DataFrame([{"date": ex, "action": "split", "value": 2.0}])})
    c.calls.clear()
    refresher(db, settings, source(tmp_path, c), FakeSource("yfinance"), actions=acts).run("IN", ai=False)
    starts = [date.fromisoformat(s[:10]) for _, s, _ in c.calls]
    assert starts[0] >= TODAY - timedelta(days=20) and min(starts) < TODAY - timedelta(days=700)  # then a full reload
    stored = db.get_prices("IN:INFY")
    before = float(stored[stored["date"] < ex]["close"].iloc[-1])
    after = float(stored[stored["date"] >= ex]["close"].iloc[0])
    assert abs(after / before - 1) < 0.1  # back-adjusted: no 50% drop left


def test_big_jump():
    df = pd.DataFrame({"date": [date(2026, 1, 1), date(2026, 1, 2)], "close": [100.0, 104.0]})
    assert not _big_jump(98.0, df)
    assert _big_jump(210.0, df)  # last stored 210 -> 100: looks like a 1:1 bonus
    assert not _big_jump(None, df.iloc[:0])
