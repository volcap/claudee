import csv
import io
from datetime import date, datetime, timezone

import pytest
from fastapi.testclient import TestClient

from backend.api.app import create_app
from backend.ingest.holdings_csv import COLUMNS, diff, export_csv, parse_holdings_csv, source_for
from backend.ingest.symbol_master import register_holdings
from backend.models import Holding
from backend.pipeline.refresh import Refresher
from tests.conftest import TODAY, FakeSource
from tests.fake_engine import FakeIndiaEngine

AUTH = ("me", "pw")
UPDATED = datetime(2026, 12, 24, 11, 15, tzinfo=timezone.utc)


def row(source, symbol, qty, cost, market="IN", name=None, exchange="NSE", isin=None):
    return {"symbol_id": f"{market}:{symbol.split('-')[0]}", "source": source, "quantity": qty, "avg_cost": cost,
            "last_price": None, "currency": "INR" if market == "IN" else "USD", "updated_at": UPDATED,
            "market": market, "symbol": symbol.split("-")[0], "name": name, "sector": "IT", "exchange": exchange, "isin": isin}


def read(body: bytes) -> list[dict]:
    return list(csv.DictReader(io.StringIO(body.decode("utf-8-sig"))))


def test_export_has_details_and_round_trips():
    rows = [row("zerodha", "INFY", 10, 1400.0, name="Infosys", isin="INE009A01021"),
            row("angelone", "INFY", 5, 1500.0, name="Infosys"),
            row("angelone", "TCS", 2.5, 3000.0, name="=HYPERLINK(evil)")]
    prices = {"IN:INFY": (1600.0, date(2026, 12, 23))}
    analyses = {"IN:INFY": {"views": {"short": {"view": "Hold"}, "medium": {"view": "Accumulate"}, "long": {"view": "Hold"}},
                            "technical": 61.4, "fundamental": 72, "news": 55, "engine_verdict": "BUY"}}
    body = export_csv(rows, prices, analyses)
    assert body.startswith(b"\xef\xbb\xbf")  # BOM: Excel shows the file as UTF-8
    out = read(body)
    assert list(out[0].keys()) == COLUMNS and len(out) == 3
    z = next(r for r in out if r["broker"] == "Zerodha")
    assert (z["symbol"], z["quantity"], z["avg_cost"], z["invested"], z["last_price"], z["current_value"], z["pnl"],
            z["pnl_pct"]) == ("INFY", "10", "1400", "14000", "1600", "16000", "2000", "14.29")
    assert (z["medium_view"], z["technical_score"], z["ai_verdict"], z["isin"]) == ("Accumulate", "61", "BUY", "INE009A01021")
    assert z["price_date"] == "2026-12-23" and z["holdings_as_of"] == "2026-12-24 16:45"  # shown in IST
    tcs = next(r for r in out if r["symbol"] == "TCS")
    assert tcs["name"].startswith("'=") and tcs["quantity"] == "2.5"  # formula guard
    back = parse_holdings_csv(body)
    assert back.errors == [] and set(back.holdings) == {"zerodha", "angelone"}
    assert [(h.symbol, h.quantity, h.avg_cost) for h in back.holdings["angelone"]] == [("INFY", 5.0, 1500.0), ("TCS", 2.5, 3000.0)]
    assert back.holdings["zerodha"][0].isin == "INE009A01021"


def test_hand_made_excel_style_file():
    text = ("Broker;TradingSymbol;Qty;Average Price;Exchange\n"
            "Zerodha;NSE:RELIANCE-EQ;1,000;₹2,450.50;\n"
            "Angel One;HDFCBANK.BO;3;1600;\n"
            "Groww;ITC.NS;10;;\n"
            "\n")
    res = parse_holdings_csv(text.encode("utf-8"))
    assert res.errors == []
    rel = res.holdings["zerodha"][0]
    assert (rel.symbol, rel.quantity, rel.avg_cost, rel.exchange) == ("RELIANCE", 1000.0, 2450.5, "NSE")
    assert res.holdings["angelone"][0].exchange == "BSE" and res.holdings["angelone"][0].symbol == "HDFCBANK"
    assert res.holdings["groww"][0].avg_cost is None


def test_windows_encoding_and_no_broker_column():
    res = parse_holdings_csv("symbol,quantity,avg_cost,name\nM&M,4,2900,Mahindra – Mahindra\n".encode("cp1252"))
    assert res.errors == [] and res.holdings["manual"][0].symbol == "M&M"
    assert any("No broker column" in n for n in res.notes)


def test_us_rows_and_markets():
    res = parse_holdings_csv("broker,market,symbol,quantity,avg_cost\nUS CSV,US,AAPL,5,150\nZerodha,IN,INFY,1,1500\n")
    assert res.holdings["us_csv"][0].currency == "USD" and res.holdings["zerodha"][0].market == "IN"


@pytest.mark.parametrize("text, message", [
    ("", "empty"),
    ("broker,name\nZerodha,x\n", "Missing column(s): symbol, quantity"),
    ("broker,symbol,quantity\nZerodha,INFY,abc\n", "is not a number"),
    ("broker,symbol,quantity\nZerodha,INFY,0\n", "above 0"),
    ("broker,symbol,quantity,avg_cost\nZerodha,INFY,1,-5\n", "negative"),
    ("broker,symbol,quantity\nZerodha,IN FY!,1\n", "not a valid NSE/BSE symbol"),
    ("broker,market,symbol,quantity\nZerodha,UK,VOD,1\n", "market must be IN or US"),
    ("broker,symbol,quantity,exchange\nZerodha,INFY,1,NYSE\n", "exchange must be NSE or BSE"),
    ("broker,symbol,quantity\n\n", "No holdings found"),
])
def test_errors(text, message):
    res = parse_holdings_csv(text)
    assert not res.ok and any(message in e for e in res.errors), res.errors


def test_too_big():
    assert "larger than 2 MB" in parse_holdings_csv(b"x" * 2_000_001).errors[0]


def test_duplicate_rows_are_noted_and_added():
    res = parse_holdings_csv("broker,symbol,quantity,avg_cost\nZerodha,INFY,10,100\nZerodha,INFY,10,200\n")
    assert res.errors == [] and len(res.holdings["zerodha"]) == 2 and "added together" in res.notes[0]


def test_source_names():
    assert source_for("Angel One") == source_for("angel") == "angelone"
    assert source_for("ZERODHA") == "zerodha" and source_for("") == "manual" and source_for("ICICI Direct") == "icici_direct"


def test_diff():
    cur = [{"symbol_id": "IN:INFY", "symbol": "INFY", "quantity": 10}, {"symbol_id": "IN:TCS", "symbol": "TCS", "quantity": 1}]
    new = [Holding("IN", "INFY", 12, 1.0, "INR", "zerodha"), Holding("IN", "ITC", 5, 1.0, "INR", "zerodha")]
    assert diff(cur, new) == {"rows": 2, "current": 2, "added": ["ITC"], "removed": ["TCS"], "quantity_changed": ["INFY"]}


# ── through the page's API ───────────────────────────────────
class FakeBroker:
    def __init__(self, holdings, fail=None):
        self.holdings, self.fail = holdings, fail

    def fetch_holdings(self):
        if self.fail:
            raise self.fail
        return self.holdings


def make_client(db, settings, zerodha=None, angelone=None):
    r = Refresher(db, settings, source_provider=lambda: (lambda info: []), zerodha=zerodha, angelone=angelone,
                  actions_source=FakeSource("yf"), metadata_fetch=None, today=lambda: TODAY)
    app = create_app(settings, db, r, zerodha_factory=lambda s, d: zerodha, angelone_factory=lambda s, d: angelone,
                     start_scheduler=False, india_engine=FakeIndiaEngine())
    return TestClient(app), r


def test_sync_download_upload_round_trip(db, settings):
    z = FakeBroker([Holding("IN", "INFY", 10, 1400.0, "INR", "zerodha", "NSE")])
    a = FakeBroker([Holding("IN", "INFY", 5, 1500.0, "INR", "angelone", "NSE"), Holding("IN", "TCS", 2, 3000.0, "INR", "angelone", "NSE")])
    client, _ = make_client(db, settings, z, a)
    with client as c:
        assert c.get("/api/holdings/export.csv", auth=AUTH).status_code == 404  # nothing loaded yet
        sync = c.post("/api/holdings/sync", auth=AUTH).json()
        assert "Zerodha: 1 holdings" in sync["notes"] and "Angel One: 2 holdings" in sync["notes"]
        assert {b["broker"]: b["rows"] for b in sync["brokers"]} == {"Zerodha": 1, "Angel One": 2}
        r = c.get("/api/holdings/export.csv", auth=AUTH)
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
        assert 'filename="holdings-' in r.headers["content-disposition"]
        exported = r.content
        assert [(x["broker"], x["symbol"], x["quantity"]) for x in read(exported)] == \
            [("Angel One", "INFY", "5"), ("Angel One", "TCS", "2"), ("Zerodha", "INFY", "10")]

        # brokers change later; restoring the file brings the old holdings back
        db.replace_positions("angelone", [Holding("IN", "ITC", 7, 400.0, "INR", "angelone", "NSE")])
        register_holdings(db, [Holding("IN", "ITC", 7, 400.0, "INR", "angelone", "NSE")])
        preview = c.post("/api/holdings/import", auth=AUTH, files={"file": ("h.csv", exported, "text/csv")}).json()
        assert preview["applied"] is False
        ang = next(b for b in preview["brokers"] if b["source"] == "angelone")
        assert ang["added"] == ["INFY", "TCS"] and ang["removed"] == ["ITC"]
        assert {p["symbol"] for p in db.current_positions()} == {"INFY", "ITC"}  # preview saved nothing
        done = c.post("/api/holdings/import?apply=true", auth=AUTH, files={"file": ("h.csv", exported, "text/csv")}).json()
        assert done["applied"] is True
        hs = {h["symbol"]: h for h in c.get("/api/holdings", auth=AUTH).json()["holdings"]}
        assert set(hs) == {"INFY", "TCS"} and hs["INFY"]["quantity"] == 15 and hs["INFY"]["source"] == "angelone+zerodha"


def test_upload_leaves_other_brokers_alone(db, settings):
    client, _ = make_client(db, settings)
    zh = [Holding("IN", "INFY", 10, 1400.0, "INR", "zerodha", "NSE")]
    register_holdings(db, zh)
    db.replace_positions("zerodha", zh)
    with client as c:
        r = c.post("/api/holdings/import?apply=true", auth=AUTH,
                   files={"file": ("a.csv", b"broker,symbol,quantity,avg_cost\nAngel One,TCS,2,3000\n", "text/csv")}).json()
        assert r["untouched"] == ["Zerodha"]
        assert sorted((p["symbol"], p["source"]) for p in db.current_positions()) == [("INFY", "zerodha"), ("TCS", "angelone")]


def test_upload_errors_save_nothing(db, settings):
    client, _ = make_client(db, settings)
    with client as c:
        bad = c.post("/api/holdings/import?apply=true", auth=AUTH,
                     files={"file": ("b.csv", b"broker,symbol,quantity\nZerodha,INFY,1\nZerodha,TCS,-1\n", "text/csv")})
        assert bad.status_code == 422 and "Row 3" in bad.json()["detail"]["errors"][0]
        assert db.current_positions() == []
        assert c.post("/api/holdings/import", auth=("me", "nope"), files={"file": ("b.csv", b"x", "text/csv")}).status_code == 401


def test_sync_keeps_stored_holdings_when_login_needed(db, settings):
    stored = [Holding("IN", "TCS", 2, 3000.0, "INR", "angelone", "NSE")]
    register_holdings(db, stored)
    db.replace_positions("angelone", stored)
    a = FakeBroker([], fail=PermissionError("Angel One login needed: enter today's TOTP code on the Settings tab"))
    client, _ = make_client(db, settings, None, a)
    with client as c:
        sync = c.post("/api/holdings/sync", auth=AUTH).json()
        assert any("login needed" in n for n in sync["notes"])
        assert [x["symbol"] for x in read(c.get("/api/holdings/export.csv", auth=AUTH).content)] == ["TCS"]


def test_sync_while_refresh_running(db, settings):
    _, r = make_client(db, settings)
    r._lock.acquire()
    try:
        assert "refresh is running" in r.sync_holdings()[0]
    finally:
        r._lock.release()
