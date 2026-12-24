import inspect
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from backend.api.app import create_app
from backend.ingest import angelone
from backend.ingest.angelone import BASE, HOLDINGS, HOLDINGS_OLD, LOGIN, AngelOneClient, parse_holdings, totp
from backend.ingest.symbol_master import register_holdings
from backend.models import IST, Holding
from backend.pipeline.refresh import Refresher
from tests.conftest import TODAY, FakeSource, make_bars
from tests.fake_engine import FakeIndiaEngine

RFC_SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # base32 of "12345678901234567890" (RFC 6238 test key)

ALL_HOLDING = {
    "holdings": [
        {"tradingsymbol": "INFY-EQ", "exchange": "NSE", "isin": "INE009A01021", "t1quantity": 2, "realisedquantity": 8,
         "quantity": 8, "averageprice": 1500.0, "ltp": 1600.0},
        {"tradingsymbol": "XYZ-BE", "exchange": "NSE", "isin": "INE000X01011", "t1quantity": 0, "realisedquantity": 5,
         "quantity": 5, "averageprice": 50, "ltp": 55},
        {"tradingsymbol": "TCS", "exchange": "BSE", "t1quantity": 0, "realisedquantity": 3, "quantity": 3,
         "averageprice": "3000.5", "ltp": None},
        {"tradingsymbol": "SOLD-EQ", "exchange": "NSE", "t1quantity": 0, "realisedquantity": 0, "quantity": 0, "averageprice": 1},
    ],
    "totalholding": {"totalholdingvalue": 1, "totalinvvalue": 1, "totalprofitandloss": 0, "totalpnlpercentage": 0},
}


class FakeAngel:
    """Stands in for the HTTP layer. Records every call; answers login and holdings like SmartAPI."""

    def __init__(self, totp_ok=None, holdings=ALL_HOLDING, expire_first=False, all_holding_works=True):
        self.calls, self.jwt_n = [], 0
        self.totp_ok, self.holdings, self.expire_first, self.all_ok = totp_ok, holdings, expire_first, all_holding_works

    def __call__(self, url, headers, body):
        path = url.removeprefix(BASE)
        self.calls.append((path, headers, body))
        assert headers["X-PrivateKey"] == "key" and headers["X-UserType"] == "USER" and headers["X-SourceID"] == "WEB"
        if path == LOGIN:
            assert body["clientcode"] == "A123" and body["password"] == "1111"
            if self.totp_ok and body["totp"] != self.totp_ok:
                return {"status": False, "message": "Invalid totp", "errorcode": "AB1050", "data": None}
            self.jwt_n += 1
            return {"status": True, "message": "SUCCESS", "data": {"jwtToken": f"Bearer jwt-{self.jwt_n}", "refreshToken": "r"}}
        assert headers["Authorization"].startswith("Bearer jwt-")
        if self.expire_first:
            self.expire_first = False
            return {"status": False, "message": "Invalid Token", "errorcode": "AG8001", "data": None}
        if path == HOLDINGS and not self.all_ok:
            return {"status": False, "message": "not found", "errorcode": "", "data": None}
        if path == HOLDINGS_OLD:
            return {"status": True, "data": self.holdings["holdings"]}
        return {"status": True, "message": "SUCCESS", "data": self.holdings}


def client(db, fake, secret=""):
    return AngelOneClient("key", "A123", "1111", db, totp_secret=secret, public_ip="1.2.3.4", post=fake)


def test_totp_matches_rfc_6238():
    assert totp(RFC_SECRET, at=59) == "287082"
    assert totp(RFC_SECRET, at=1111111109) == "081804"
    assert totp(RFC_SECRET.lower()[:16] + " " + RFC_SECRET.lower()[16:], at=59) == "287082"  # spaces/case ignored


def test_parse_holdings_strips_eq_keeps_series_and_counts_t1():
    hs = parse_holdings(ALL_HOLDING)
    assert [(h.symbol, h.quantity, h.exchange) for h in hs] == [("INFY", 10.0, "NSE"), ("XYZ-BE", 5.0, "NSE"), ("TCS", 3.0, "BSE")]
    assert hs[0].symbol_id == "IN:INFY" and hs[1].symbol_id == "IN:XYZ" and hs[0].source == "angelone"
    assert hs[2].avg_cost == 3000.5 and hs[2].last_price is None
    assert parse_holdings(ALL_HOLDING["holdings"]) == hs  # older getHolding returns a bare list
    assert parse_holdings(None) == []


def test_auto_login_with_secret_then_reuses_token(db):
    fake = FakeAngel()
    c = client(db, fake, secret=RFC_SECRET)
    assert not c.is_connected()
    assert len(c.fetch_holdings()) == 3
    assert [p for p, _, _ in fake.calls] == [LOGIN, HOLDINGS]
    assert len(fake.calls[0][2]["totp"]) == 6
    assert db.get_token("angelone")["access_token"] == "jwt-1"  # "Bearer " prefix removed
    assert c.is_connected()
    c.fetch_holdings()
    assert [p for p, _, _ in fake.calls] == [LOGIN, HOLDINGS, HOLDINGS]  # no second login
    assert fake.calls[-1][1]["Authorization"] == "Bearer jwt-1"


def test_manual_code_needed_without_secret(db):
    fake = FakeAngel(totp_ok="123456")
    c = client(db, fake)
    with pytest.raises(PermissionError, match="TOTP code"):
        c.fetch_holdings()
    with pytest.raises(ValueError):
        c.login("12ab")
    with pytest.raises(PermissionError, match="wrong TOTP"):
        c.login("654321")
    c.login("123456")
    assert len(c.fetch_holdings()) == 3


def test_expired_session_logs_in_again_once(db):
    fake = FakeAngel(expire_first=True)
    c = client(db, fake, secret=RFC_SECRET)
    db.save_token("angelone", "jwt-old", user_id="A123")
    assert len(c.fetch_holdings()) == 3
    assert [p for p, _, _ in fake.calls] == [HOLDINGS, LOGIN, HOLDINGS]


def test_falls_back_to_get_holding(db):
    fake = FakeAngel(all_holding_works=False)
    assert len(client(db, fake, secret=RFC_SECRET).fetch_holdings()) == 3
    assert [p for p, _, _ in fake.calls] == [LOGIN, HOLDINGS, HOLDINGS_OLD]


def test_token_expires_next_morning(db):
    from backend.ingest.tokens import token_status

    db.save_token("angelone", "jwt", user_id="A123", created_at=__import__("datetime").datetime.now(IST) - timedelta(days=2))
    assert token_status(db, "angelone")["connected"] is False


def test_angel_session_ends_at_midnight(db):
    from datetime import datetime

    from backend.ingest.tokens import token_status, valid_token
    from backend.models import token_expiry

    evening = datetime(2026, 12, 18, 21, 0, tzinfo=IST)
    assert token_expiry(evening, "angelone") == datetime(2026, 12, 19, 0, 0, tzinfo=IST)
    assert token_expiry(evening) == datetime(2026, 12, 19, 6, 0, tzinfo=IST)  # Kite / Fyers unchanged
    db.save_token("angelone", "jwt", user_id="A123", created_at=evening)
    assert valid_token(db, "angelone", now=datetime(2026, 12, 18, 23, 59, tzinfo=IST)) == "jwt"
    assert valid_token(db, "angelone", now=datetime(2026, 12, 19, 0, 1, tzinfo=IST)) is None
    assert token_status(db, "angelone", now=datetime(2026, 12, 19, 0, 1, tzinfo=IST))["reason"] == "login expired"


def test_holdings_only_no_order_endpoints():
    src = inspect.getsource(angelone)
    for word in ("placeOrder", "modifyOrder", "cancelOrder", "order/v1", "convertPosition", "gtt"):
        assert word not in src
    with pytest.raises(PermissionError):
        angelone._default_post(BASE + "/rest/secure/angelbroking/order/v1/placeOrder", {}, {})


def test_missing_settings_raise(db):
    with pytest.raises(ValueError):
        AngelOneClient("", "A123", "1111", db)


def test_engine_env_drops_angel_secrets():
    import engines.india_vibe.client as ec

    assert '"ANGEL"' in inspect.getsource(ec)  # the engine process never gets ANGEL_* values


# ── refresh and page ─────────────────────────────────────────
class FakeZerodha:
    def fetch_holdings(self):
        return [Holding("IN", "INFY", 10, 1400.0, "INR", "zerodha", "NSE")]


def test_refresh_combines_both_brokers(db, settings, two_years_ago):
    series = {s: make_bars(two_years_ago, TODAY) for s in ("IN:INFY", "IN:XYZ", "IN:TCS")}
    ang = client(db, FakeAngel(), secret=RFC_SECRET)
    r = Refresher(db, settings, source_provider=lambda: (lambda info: [FakeSource("yfinance", series)]),
                  zerodha=FakeZerodha(), angelone=ang, actions_source=FakeSource("yf"), metadata_fetch=None,
                  today=lambda: TODAY)
    _, summary = r.run("IN", ai=False)
    assert "Angel One: 3 holdings" in summary.holdings_source_notes and "Zerodha: 1 holdings" in summary.holdings_source_notes
    pos = {p["symbol_id"]: p for p in db.current_positions()}
    assert set(pos) == {"IN:INFY", "IN:XYZ", "IN:TCS"}
    infy = pos["IN:INFY"]
    assert infy["quantity"] == 20 and infy["source"] == "angelone+zerodha" and infy["avg_cost"] == pytest.approx(1450.0)
    assert sorted(b["source"] for b in infy["by_source"]) == ["angelone", "zerodha"]
    assert pos["IN:TCS"]["source"] == "angelone"


def test_refresh_keeps_stored_angel_holdings_when_login_needed(db, settings):
    hs = [Holding("IN", "TCS", 3, 3000.0, "INR", "angelone", "NSE")]
    register_holdings(db, hs)
    db.replace_positions("angelone", hs)
    r = Refresher(db, settings, source_provider=lambda: (lambda info: []), angelone=client(db, FakeAngel()),
                  actions_source=FakeSource("yf"), metadata_fetch=None, today=lambda: TODAY)
    _, summary = r.run("IN", ai=False)
    assert any("TOTP code" in n for n in summary.holdings_source_notes)
    assert [p["symbol_id"] for p in db.current_positions()] == ["IN:TCS"]


def test_api_login_status_and_holdings(db, settings):
    fake = FakeAngel(totp_ok="123456")
    ang = client(db, fake)
    r = Refresher(db, settings, source_provider=lambda: (lambda info: []), angelone=ang,
                  actions_source=FakeSource("yf"), metadata_fetch=None, today=lambda: TODAY)
    app = create_app(settings, db, r, zerodha_factory=lambda s, d: None, angelone_factory=lambda s, d: ang,
                     start_scheduler=False, india_engine=FakeIndiaEngine())
    auth = ("me", "pw")
    with TestClient(app) as c:
        st = c.get("/api/status", auth=auth).json()["angelone"]
        assert st["connected"] is False and st["auto_login"] is False and st["prices_mode"] == "fallback"
        assert c.post("/api/angelone/login", auth=("me", "bad"), json={"code": "123456"}).status_code == 401
        bad = c.post("/api/angelone/login", auth=auth, json={"code": "000000"})
        assert bad.status_code == 400 and "wrong TOTP" in bad.json()["detail"]
        ok = c.post("/api/angelone/login", auth=auth, json={"code": "123456"}).json()
        assert ok == {"ok": True, "holdings": 3}
        st = c.get("/api/status", auth=auth).json()["angelone"]
        assert st["connected"] is True and st["user_id"] == "A123"
        hs = {h["symbol"]: h for h in c.get("/api/holdings", auth=auth).json()["holdings"]}
        assert set(hs) == {"INFY", "XYZ", "TCS"} and hs["INFY"]["by_source"][0]["source"] == "angelone"
        assert "1111" not in c.get("/api/status", auth=auth).text  # the PIN never reaches the page
        assert c.post("/api/angelone/logout", auth=auth).json() == {"ok": True}
        assert c.get("/api/status", auth=auth).json()["angelone"]["connected"] is False


def test_api_angel_not_configured(db, settings):
    app = create_app(settings, db, Refresher(db, settings, source_provider=lambda: (lambda info: []), metadata_fetch=None),
                     zerodha_factory=lambda s, d: None, start_scheduler=False, india_engine=FakeIndiaEngine())
    with TestClient(app) as c:
        assert c.get("/api/status", auth=("me", "pw")).json()["angelone"]["configured"] is False
        assert c.post("/api/angelone/login", auth=("me", "pw"), json={}).status_code == 400
