from datetime import datetime, timedelta

from backend.ingest.symbol_master import enrich_metadata, register_holdings, symbol_for_india, symbol_for_us
from backend.ingest.tokens import token_status, valid_token
from backend.ingest.us_csv import parse_us_csv
from backend.ingest.zerodha import ZerodhaClient, parse_holdings
from backend.models import IST, Holding, base_symbol, token_expiry


# ── US CSV ───────────────────────────────────────────────────
def test_us_csv_basic_and_aliases():
    r = parse_us_csv(b"Ticker,Shares,Average Cost\naapl,10,150.5\nBRK.B,2,\n$MSFT,1.5,\"1,200.00\"\n")
    assert r.ok, r.errors
    assert [(h.symbol, h.quantity, h.avg_cost) for h in r.holdings] == [
        ("AAPL", 10.0, 150.5), ("BRK.B", 2.0, None), ("MSFT", 1.5, 1200.0)]
    assert all(h.market == "US" and h.currency == "USD" for h in r.holdings)


def test_us_csv_reports_every_bad_row():
    r = parse_us_csv("symbol,quantity,avg_cost,currency\nAAPL,-1,10,USD\n123,1,1,USD\nTSLA,x,1,USD\nNVDA,1,5,EUR\nAAPL,1,1,USD\nAAPL,2,2,USD\n")
    assert len(r.holdings) == 1
    assert len(r.errors) == 5
    assert any("already appears" in e for e in r.errors)


def test_us_csv_missing_columns_and_empty():
    assert "Missing column" in parse_us_csv("name,amount\nx,1\n").errors[0]
    assert parse_us_csv("").errors == ["File is empty"]
    assert parse_us_csv("symbol,quantity\n").errors == ["No positions found in the file"]


# ── Zerodha ──────────────────────────────────────────────────
KITE_ROWS = [
    {"tradingsymbol": "INFY", "exchange": "NSE", "isin": "INE009A01021", "quantity": 10, "t1_quantity": 2,
     "average_price": 1400.0, "last_price": 1600.0},
    {"tradingsymbol": "XYZ-BE", "exchange": "NSE", "isin": "INE000X", "quantity": 5, "t1_quantity": 0,
     "average_price": 50, "last_price": 55},
    {"tradingsymbol": "SOLD", "exchange": "NSE", "quantity": 0, "t1_quantity": 0, "average_price": 1},
]


def test_parse_holdings_counts_t1_and_skips_zero():
    hs = parse_holdings(KITE_ROWS)
    assert [(h.symbol, h.quantity) for h in hs] == [("INFY", 12.0), ("XYZ-BE", 5.0)]
    assert hs[1].symbol_id == "IN:XYZ"


class FakeKite:
    def __init__(self, api_key):
        self.api_key, self.token = api_key, None

    def login_url(self):
        return f"https://kite.zerodha.com/connect/login?api_key={self.api_key}&v=3"

    def generate_session(self, request_token, api_secret):
        assert request_token == "req" and api_secret == "secret"
        return {"access_token": "tok-123", "user_id": "AB1234"}

    def set_access_token(self, token):
        self.token = token

    def holdings(self):
        assert self.token == "tok-123"
        return KITE_ROWS


def test_zerodha_login_and_holdings(db):
    z = ZerodhaClient("key", "secret", db, kite_factory=FakeKite)
    assert "api_key=key" in z.login_url()
    assert not z.is_connected()
    z.complete_login("req")
    assert z.is_connected()
    assert len(z.fetch_holdings()) == 2


def test_zerodha_without_login_raises(db):
    z = ZerodhaClient("key", "secret", db, kite_factory=FakeKite)
    try:
        z.fetch_holdings()
    except PermissionError as e:
        assert "login needed" in str(e)
    else:
        raise AssertionError("expected PermissionError")


# ── tokens ───────────────────────────────────────────────────
def test_token_expiry_rules():
    evening = datetime(2026, 12, 18, 20, 0, tzinfo=IST)
    assert token_expiry(evening) == datetime(2026, 12, 19, 6, 0, tzinfo=IST)
    early = datetime(2026, 12, 18, 2, 0, tzinfo=IST)
    assert token_expiry(early) == datetime(2026, 12, 18, 6, 0, tzinfo=IST)


def test_valid_token_respects_expiry(db):
    created = datetime(2026, 12, 18, 9, 0, tzinfo=IST)
    db.save_token("zerodha", "t", "U1", created_at=created)
    assert valid_token(db, "zerodha", now=created + timedelta(hours=10)) == "t"
    assert valid_token(db, "zerodha", now=datetime(2026, 12, 19, 6, 1, tzinfo=IST)) is None
    assert token_status(db, "zerodha", now=datetime(2026, 12, 19, 7, 0, tzinfo=IST))["reason"] == "login expired"
    assert token_status(db, "fyers")["connected"] is False


# ── symbol master ────────────────────────────────────────────
def test_symbol_mapping():
    s = symbol_for_india("XYZ-BE", "NSE")
    assert (s.symbol_id, s.yf_ticker, s.fyers_symbol, s.series) == ("IN:XYZ", "XYZ.NS", "NSE:XYZ-BE", "BE")
    s = symbol_for_india("M&M")
    assert (s.yf_ticker, s.fyers_symbol) == ("M&M.NS", "NSE:M&M-EQ")
    b = symbol_for_india("HDFCBANK", "BSE")   # bought on BSE: still priced from the NSE listing
    assert (b.yf_ticker, b.fyers_symbol, b.exchange) == ("HDFCBANK.NS", "NSE:HDFCBANK-EQ", "NSE")
    u = symbol_for_us("brk.b")
    assert (u.symbol_id, u.yf_ticker) == ("US:BRK.B", "BRK-B")
    assert base_symbol("US", "BRK-B") == ("BRK-B", None)


def test_positions_merge_duplicate_lots_and_replace(db):
    lots = [Holding("IN", "INFY", 10, 100.0, "INR", "zerodha", "NSE"),
            Holding("IN", "INFY", 10, 200.0, "INR", "zerodha", "BSE")]
    register_holdings(db, lots)
    db.replace_positions("zerodha", lots)
    pos = db.current_positions()
    assert len(pos) == 1 and pos[0]["quantity"] == 20 and pos[0]["avg_cost"] == 150.0
    db.replace_positions("zerodha", [])
    assert db.current_positions() == []


def test_enrich_metadata_only_fills_missing(db):
    register_holdings(db, [Holding("US", "AAPL", 1, 1.0, "USD", "us_csv")])
    calls = []

    def fetch(info):
        calls.append(info.symbol_id)
        return {"name": "Apple Inc.", "sector": "Technology", "industry": "Consumer Electronics"}

    assert enrich_metadata(db, ["US:AAPL"], fetch) == 1
    assert db.get_symbol("US:AAPL").sector == "Technology"
    assert enrich_metadata(db, ["US:AAPL"], fetch) == 0  # already complete
    assert calls == ["US:AAPL"]



def test_ticker_change_drops_stored_prices(db):
    from backend.models import SymbolInfo
    from tests.conftest import TODAY, make_bars

    db.upsert_symbol(SymbolInfo("IN:ONGC", "IN", "ONGC", "INR", exchange="BSE", yf_ticker="ONGC.BO"))
    db.upsert_prices("IN:ONGC", make_bars(TODAY.replace(month=11, day=13), TODAY), "yfinance")
    register_holdings(db, [Holding("IN", "ONGC", 56, 213.0, "INR", "zerodha", "BSE")])
    assert db.get_symbol("IN:ONGC").yf_ticker == "ONGC.NS"
    assert db.price_range("IN:ONGC")[2] == 0   # reloaded from NSE on the next refresh
