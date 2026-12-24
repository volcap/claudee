"""Funds & FII: NSE shareholding filings, fund portfolio files, month-on-month fund activity, the API."""

import io
import time
import zipfile
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from backend.funds import mf_parse, mf_sources, shareholding
from backend.funds.service import FundsService
from tests.conftest import TODAY

AUTH = ("me", "pw")
ISIN = {"INFY": "INE009A01021", "TCS": "INE467B01029", "ZOMATO": "INE758T01015", "POLYCAB": "INE455K01017",
        "KAYNES": "INE918Z01012", "HDFCBANK": "INE040A01034"}


def workbook(month_text: str, schemes: dict[str, list[tuple[str, float, float, float]]], amc: str = "Sample Mutual Fund",
             fraction_pct: bool = False) -> bytes:
    """An AMC-style monthly portfolio: one sheet per scheme, title rows, then the holdings table."""
    import openpyxl

    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for i, (name, rows) in enumerate(schemes.items()):
        ws = wb.create_sheet(f"S{i + 1}")
        ws.append([amc])
        ws.append([f"{name} (An open ended equity scheme)"])
        ws.append([f"Monthly Portfolio Statement as on {month_text}"])
        ws.append([])
        ws.append(["Name of the Instrument", "ISIN", "Industry / Rating", "Quantity", "Market/Fair Value (Rs. in Lacs)", "% to Net Assets"])
        ws.append(["Equity & Equity related"])
        total = 0
        for sym, qty, value_lakh, pct in rows:
            ws.append([f"{sym} Limited", ISIN[sym], "Industry", qty, value_lakh, pct / 100 if fraction_pct else pct])
            total += pct
        ws.append(["Total", None, None, None, None, None])
        ws.append(["Treasury Bill", "IN002026Z123", "Sovereign", 1000, 99.5, 1.2])  # not equity: ignored
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


OCT = {
    "Sample Small Cap Fund": [("KAYNES", 1000, 500.0, 4.0), ("POLYCAB", 2000, 1300.0, 6.0), ("ZOMATO", 5000, 120.0, 1.0)],
    "Sample Flexi Cap Fund": [("INFY", 10000, 1500.0, 8.0), ("HDFCBANK", 8000, 1300.0, 7.0), ("POLYCAB", 500, 325.0, 2.0)],
}
NOV = {
    "Sample Small Cap Fund": [("KAYNES", 1500, 800.0, 5.5), ("POLYCAB", 2000, 1350.0, 6.1), ("TCS", 300, 120.0, 0.8)],  # ZOMATO exited
    "Sample Flexi Cap Fund": [("INFY", 9000, 1400.0, 7.2), ("HDFCBANK", 16000, 1320.0, 7.1), ("POLYCAB", 500, 330.0, 2.0)],  # HDFCBANK split 1:2
}


# ── shareholding ─────────────────────────────────────────────
XBRL = """<?xml version="1.0"?><xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance" xmlns:in-bse-shp="x">
<in-bse-shp:ShareholdingAsAPercentageOfTotalNumberOfShares contextRef="ShareholdingOfPromoterAndPromoterGroup_ContextI">0.4512</in-bse-shp:ShareholdingAsAPercentageOfTotalNumberOfShares>
<in-bse-shp:ShareholdingAsAPercentageOfTotalNumberOfShares contextRef="InstitutionsForeign_ContextI">{fii}</in-bse-shp:ShareholdingAsAPercentageOfTotalNumberOfShares>
<in-bse-shp:ShareholdingAsAPercentageOfTotalNumberOfShares contextRef="InstitutionsDomestic_ContextI">0.2</in-bse-shp:ShareholdingAsAPercentageOfTotalNumberOfShares>
<in-bse-shp:ShareholdingAsAPercentageOfTotalNumberOfShares contextRef="MutualFundsOrUTI_ContextI">{mf}</in-bse-shp:ShareholdingAsAPercentageOfTotalNumberOfShares>
<in-bse-shp:WhetherAnySharesHeldByPromotersAreEncumberedUnderPledged contextRef="MainI">false</in-bse-shp:WhetherAnySharesHeldByPromotersAreEncumberedUnderPledged>
</xbrli:xbrl>"""


def test_xbrl_parsed_to_percentages():
    r = shareholding.parse_xbrl(XBRL.format(fii="0.1834", mf="0.0921"))
    assert r == {"promoter": 45.12, "fii": 18.34, "dii": 20.0, "mf": 9.21, "pledged": False}


def test_quarter_changes():
    master = [{"date": "30-SEP-2026", "xbrl": "https://x/q3.xml"}, {"date": "30-JUN-2026", "xbrl": "https://x/q2.xml"},
              {"date": "30-SEP-2026", "xbrl": "https://x/q3-old.xml"}]
    qs = shareholding.quarters_from_master(master)
    assert [q["xbrl"] for q in qs] == ["https://x/q3.xml", "https://x/q2.xml"]
    texts = {"https://x/q3.xml": XBRL.format(fii="0.20", mf="0.10"), "https://x/q2.xml": XBRL.format(fii="0.18", mf="0.11")}
    rows, err = shareholding.fetch_symbol(lambda p: master, texts.__getitem__, "INFY", have=set())
    assert err is None and len(rows) == 2
    c = shareholding.changes(rows)
    assert c["fii"] == 20.0 and c["fii_chg"] == 2.0 and c["mf_chg"] == -1.0 and c["prev_quarter"] == date(2026, 6, 30)
    rows, _ = shareholding.fetch_symbol(lambda p: master, texts.__getitem__, "INFY", have={date(2026, 9, 30)})
    assert [r["quarter_end"] for r in rows] == [date(2026, 6, 30)]  # stored quarters are not fetched again


# ── portfolio files ──────────────────────────────────────────
def test_portfolio_workbook_is_read():
    p = mf_parse.parse_file(__import__("pathlib").Path("upload.xlsx"), workbook("November 30, 2026", NOV))
    assert p.amc == "Sample Mutual Fund" and p.month == date(2026, 11, 30)
    names = {s.name: s for s in p.schemes}
    small = names["Sample Small Cap Fund"]
    assert small.category == "Small Cap" and [r["isin"] for r in small.rows] == [ISIN["KAYNES"], ISIN["POLYCAB"], ISIN["TCS"]]
    assert small.rows[0]["quantity"] == 1500 and small.rows[0]["value_cr"] == 8.0 and small.rows[0]["pct_nav"] == 5.5


def test_fractions_html_tables_and_zips():
    frac = mf_parse.parse_file(__import__("pathlib").Path("x.xlsx"), workbook("30th Nov 2026", NOV, fraction_pct=True))
    assert frac.schemes[0].rows[0]["pct_nav"] == 5.5
    html = (b"<html><table><tr><td>Demo Mutual Fund</td></tr><tr><td>Demo Mid Cap Fund</td></tr>"
            b"<tr><td>Portfolio as on 31-Oct-2026</td></tr>"
            b"<tr><td>Name of Instrument</td><td>ISIN</td><td>Quantity</td><td>Market Value (Rs. Lakh)</td><td>% to NAV</td></tr>"
            b"<tr><td>Polycab India</td><td>INE455K01017</td><td>1,200</td><td>780.5</td><td>3.2</td></tr></table></html>")
    h = mf_parse.parse_file(__import__("pathlib").Path("portfolio.xls"), html)
    assert h.schemes[0].name == "Demo Mid Cap Fund" and h.schemes[0].category == "Mid Cap" and h.month == date(2026, 10, 31)
    assert h.schemes[0].rows[0]["quantity"] == 1200
    z = io.BytesIO()
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("Small.xlsx", workbook("November 30, 2026", {"Sample Small Cap Fund": NOV["Sample Small Cap Fund"]}))
        zf.writestr("Flexi.xlsx", workbook("November 30, 2026", {"Sample Flexi Cap Fund": NOV["Sample Flexi Cap Fund"]}))
    zp = mf_parse.parse_file(__import__("pathlib").Path("all.zip"), z.getvalue())
    assert {s.name for s in zp.schemes} == set(NOV)


def test_amfi_categories_beat_names():
    nav = ("Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;Scheme Name;Net Asset Value;Date\n\n"
           "Open Ended Schemes(Equity Scheme - Mid Cap Fund)\n\nKotak Mahindra Mutual Fund\n\n"
           "112090;INF174K01LS2;-;Kotak Emerging Equity Fund - Direct Plan - Growth;145.2;19-Dec-2026\n"
           "Open Ended Schemes(Equity Scheme - Flexi Cap Fund)\n"
           "122639;INF879O01019;-;Parag Parikh Flexi Cap Fund - Direct Plan - Growth;90.1;19-Dec-2026\n")
    t = mf_sources.parse_amfi_nav(nav)
    assert mf_sources.amfi_category("KOTAK EMERGING EQUITY FUND", t) == "Mid Cap"
    assert mf_sources.amfi_category("Parag Parikh Flexi Cap Fund", t) == "Flexi Cap"
    assert mf_sources.amfi_category("Unrelated Fund", t) is None


def test_source_urls_match_the_fund_house_files():
    srcs = {s["id"]: s for s in mf_sources.load_sources(__import__("backend.config", fromlist=["CONFIG_DIR"]).CONFIG_DIR)}
    months, _ = mf_sources.discover(srcs["nippon"], lambda u: "", date(2026, 12, 22))
    assert months[0] == (date(2026, 11, 30), ["https://mf.nipponindiaim.com/InvestorServices/FactsheetsDocuments/NIMF-MONTHLY-PORTFOLIO-30-Nov-26.xls"])
    page = '<a href="/downloads/portfolio-disclosure/2026/PPFAS_Monthly_Portfolio_Report_September_30_2026.xlsx?07102026">C</a>'
    months, _ = mf_sources.discover(srcs["ppfas"], lambda u: page, date(2026, 12, 22))
    sept = dict(months)[date(2026, 9, 30)]
    assert sept[0].startswith("https://amc.ppfas.com/downloads/portfolio-disclosure/2026/PPFAS_Monthly_Portfolio_Report_September_30_2026.xlsx")


# ── service ──────────────────────────────────────────────────
@pytest.fixture
def svc(db, settings):
    db.replace_universe([{"symbol": s, "name": f"{s} Ltd", "isin": i, "nifty500": True} for s, i in ISIN.items()])
    files = {"oct": workbook("October 31, 2026", OCT), "nov": workbook("November 30, 2026", NOV)}
    return FundsService(db, settings, symbols=lambda: [{"symbol": s} for s in ISIN], fetch_text=lambda u: "",
                        fetch_bytes=lambda u: files["nov" if "Nov" in u else "oct"], today=lambda: TODAY, pause=0,
                        sleep=lambda s: None), files


def test_month_on_month_activity_with_split_guard(svc):
    s, files = svc
    assert s.ingest(files["oct"], "a.xlsx", "upload:a")["status"] == "ok"
    assert s.ingest(files["oct"], "a-again.xlsx", "upload:b")["status"] == "known"  # same file read once
    s.ingest(files["nov"], "b.xlsx", "upload:c")
    act = {r["symbol"]: r for r in s.activity("Small Cap")["rows"]}
    assert act["KAYNES"]["up"] == 1 and act["KAYNES"]["net_buy_cr"] == round(500 * 8.0 / 1500, 2)
    assert act["TCS"]["new"] == 1 and act["ZOMATO"]["exits"] == 1 and act["ZOMATO"]["funds"] == 0
    allx = {r["symbol"]: r for r in s.activity("All active equity")["rows"]}
    assert allx["POLYCAB"]["funds"] == 2 and allx["HDFCBANK"]["up"] == 0  # 2x quantity = split, not buying
    assert allx["INFY"]["down"] == 1 and allx["INFY"]["net_buy_cr"] < 0
    det = s.scheme_detail("Sample Mutual Fund", "Sample Small Cap Fund")
    assert {r["symbol"]: r["status"] for r in det["rows"]} == {"KAYNES": "up", "POLYCAB": "same", "TCS": "new", "ZOMATO": "exit"}
    ov = s.overlap(("Sample Mutual Fund", "Sample Small Cap Fund"), ("Sample Mutual Fund", "Sample Flexi Cap Fund"))
    assert ov["overlap_pct"] == 2.0 and [c["symbol"] for c in ov["common"]] == ["POLYCAB"]
    held = s.stock_funds("POLYCAB")
    assert {f["scheme"] for f in held["funds"]} == set(NOV)


def test_first_month_is_not_called_new(svc):
    s, files = svc
    s.ingest(files["nov"], "b.xlsx", "upload:c")
    rows = s.activity("All active equity")["rows"]
    assert all(r["new"] == 0 for r in rows) and s.activity("All active equity")["compared"] == 0


def test_auto_download_and_inbox(svc, settings):
    s, files = svc
    out = s.refresh_mf()
    assert out["status"] == "ok"
    assert {m["month"] for m in out["sources"]["nippon"]["loaded"] + out["sources"]["nippon"]["failed"]} >= {"2026-11-30"}
    inbox = s.mf_dir / "inbox"
    (inbox / "junk.xlsx").write_bytes(b"not a workbook")
    out = s.refresh_mf()
    assert out["inbox"][0]["status"] == "failed"
    st = s.status()
    assert st["mf"]["amcs"] >= 1 and st["mf"]["latest_month"] == date(2026, 11, 30)


def test_shareholding_job(svc):
    s, _ = svc
    texts = {"https://x/q3.xml": XBRL.format(fii="0.20", mf="0.10"), "https://x/q2.xml": XBRL.format(fii="0.18", mf="0.11")}

    class FakeSession:
        class client:
            @staticmethod
            def get(url, headers=None):
                return type("R", (), {"text": texts[url], "raise_for_status": lambda self: None})()

        def get_json(self, path):
            return [{"date": "30-SEP-2026", "xbrl": "https://x/q3.xml"}, {"date": "30-JUN-2026", "xbrl": "https://x/q2.xml"}]

        def close(self):
            pass

    s.nse_session_factory = FakeSession
    out = s.refresh_shareholding()
    assert out["status"] == "ok" and out["loaded"] == 2 * len(ISIN)
    table = {r["symbol"]: r for r in s.shareholding_table()}
    assert table["INFY"]["fii_chg"] == 2.0 and table["INFY"]["quarter_end"] == date(2026, 9, 30)
    assert s.refresh_shareholding()["skipped_fresh"] == len(ISIN)  # checked within five days


# ── API ──────────────────────────────────────────────────────
@pytest.fixture
def client(db, settings, svc):
    from backend.api.app import create_app
    from backend.pipeline.refresh import Refresher
    from tests.conftest import FakeSource
    from tests.fake_engine import FakeIndiaEngine

    s, files = svc
    refresher = Refresher(db, settings, source_provider=lambda: (lambda info: [FakeSource("yfinance", {})]),
                          actions_source=FakeSource("yf"), metadata_fetch=None, today=lambda: TODAY)
    app = create_app(settings, db, refresher, start_scheduler=False, india_engine=FakeIndiaEngine(), funds=s)
    with TestClient(app) as c:
        yield c, files


def test_funds_api(client):
    c, files = client
    r = c.post("/api/funds/mf/upload", auth=AUTH, files=[("files", ("oct.xlsx", files["oct"])), ("files", ("nov.xlsx", files["nov"]))])
    assert [x["status"] for x in r.json()["results"]] == ["ok", "ok"]
    st = c.get("/api/funds/status", auth=AUTH).json()
    assert st["mf"]["schemes"] == 2 and {x["category"] for x in st["mf"]["categories"]} == {"Small Cap", "Flexi Cap"}
    act = c.get("/api/funds/mf/activity?category=Small%20Cap", auth=AUTH).json()
    assert act["month"] == "2026-11-30" and {x["symbol"] for x in act["rows"]} >= {"KAYNES", "TCS", "ZOMATO"}
    schemes = c.get("/api/funds/mf/schemes", auth=AUTH).json()["schemes"]
    assert len(schemes) == 2
    det = c.get("/api/funds/mf/scheme", params={"amc": "Sample Mutual Fund", "scheme": "Sample Small Cap Fund"}, auth=AUTH).json()
    assert det["category"] == "Small Cap"
    ov = c.get("/api/funds/mf/overlap", params={"a_amc": "Sample Mutual Fund", "a": "Sample Small Cap Fund",
                                                "b_amc": "Sample Mutual Fund", "b": "Sample Flexi Cap Fund"}, auth=AUTH).json()
    assert ov["overlap_pct"] == 2.0
    stock = c.get("/api/funds/stock/POLYCAB", auth=AUTH).json()
    assert len(stock["funds"]) == 2 and stock["shareholding"] == []
    assert c.post("/api/funds/mf/upload", auth=AUTH, files=[("files", ("x.exe", b"MZ"))]).json()["results"][0]["status"] == "failed"
    assert c.get("/api/funds/shareholding", auth=AUTH).json()["rows"] == []
