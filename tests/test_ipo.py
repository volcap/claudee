"""IPOs: NSE parsing, SEBI documents, GMP from web search, offer-document sections, the service and the API."""

import json
import time
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from backend.api.app import create_app
from backend.ipo import docs, gmp, nse, sebi
from backend.ipo.service import IpoService, lot_table, timeline
from backend.pipeline.refresh import Refresher
from tests.conftest import TODAY, FakeSource
from tests.fake_engine import FakeIndiaEngine

AUTH = ("me", "pw")

CURRENT = [
    {"symbol": "CARLSBERG", "companyName": "Carlsberg India Limited", "series": "EQ", "issueStartDate": "17-Dec-2026",
     "issueEndDate": "21-Dec-2026", "status": "Active", "issueSize": "86418887", "issuePrice": "Rs.404 to Rs.425",
     "noOfTime": "2.32"},
    {"symbol": "TINYSME", "companyName": "Tiny Sme Limited", "series": "SME", "issueStartDate": "18-DEC-2026",
     "issueEndDate": "22-DEC-2026", "status": "Active", "issueSize": "12.5 Cr", "issuePrice": "95", "lotSize": "1200"},
]
UPCOMING = [
    {"symbol": "NEWCO", "companyName": "New Co Technologies Limited", "series": "EQ", "issueStartDate": "22-Dec-2026",
     "issueEndDate": "24-Dec-2026", "status": "Forthcoming", "issuePrice": "Rs.180 to Rs.190"},
]
DETAIL = {"issueInfo": {"dataList": [
    {"title": "Lot Size", "lotSize": "35"}, {"faceValue": "1"},
    {"registrar": "MUFG Intime India Pvt Ltd"},
    {"rhpDocument": "https://nsearchives.nseindia.com/content/ipo/RHP_CARLSBERG.pdf"},
]}}
CATEGORIES = {"dataList": [{"category": "Qualified Institutional Buyers (QIBs)", "noOfTime": "0.28"},
                           {"category": "Non Institutional Investors", "noOfTime": "5.44"},
                           {"category": "Retail Individual Investors (RIIs)", "noOfTime": "2.15"},
                           {"category": "Total", "noOfTime": "2.32"}]}


def fake_nse(fail_upcoming=False):
    def get_json(path):
        if path.startswith(nse.CURRENT):
            return CURRENT
        if path.startswith("/api/all-upcoming"):
            if fail_upcoming:
                raise OSError("403 Forbidden")
            return UPCOMING
        if path.startswith("/api/ipo-detail") and "CARLSBERG" in path:
            return DETAIL
        if path.startswith("/api/ipo-active-category") and "CARLSBERG" in path:
            return CATEGORIES
        return {}
    return get_json


# ── NSE parsing ──────────────────────────────────────────────
def test_nse_lists_are_normalised():
    rows, errors = nse.fetch_ipos(fake_nse(), TODAY)
    by = {r["ipo_id"]: r for r in rows}
    assert errors == [] and set(by) == {"CARLSBERG-EQ", "TINYSME-SME", "NEWCO-EQ"}
    c = by["CARLSBERG-EQ"]
    assert (c["price_low"], c["price_high"]) == (404, 425) and c["status"] == "open" and c["board"] == "Mainboard"
    assert c["issue_size_cr"] == pytest.approx(86418887 * 425 / 1e7, rel=1e-3) and c["subscription"]["total"] == 2.32
    assert by["TINYSME-SME"]["board"] == "SME" and by["TINYSME-SME"]["issue_size_cr"] == 12.5 and by["TINYSME-SME"]["lot_size"] == 1200
    assert by["NEWCO-EQ"]["status"] == "upcoming" and by["NEWCO-EQ"]["open_date"] == date(2026, 12, 22)


def test_nse_detail_and_categories_parsed_from_any_shape():
    d = nse.parse_detail(DETAIL)
    assert d["lot_size"] == 35 and d["face_value"] == 1 and d["registrar"].startswith("MUFG")
    assert d["documents"][0]["kind"] == "RHP"
    assert nse.parse_categories(CATEGORIES) == {"qib": 0.28, "nii": 5.44, "retail": 2.15, "total": 2.32}


def test_one_failing_nse_list_keeps_the_other():
    rows, errors = nse.fetch_ipos(fake_nse(fail_upcoming=True), TODAY)
    assert len(rows) == 2 and errors and "403" in errors[0]


def test_dates_and_prices():
    assert nse.parse_date("17-DEC-2026") == date(2026, 12, 17) and nse.parse_date("2026-12-17") == date(2026, 12, 17)
    assert nse.parse_date("garbage") is None
    assert nse.parse_price("₹1,404.50 - ₹1,425") == (1404.5, 1425)


# ── calendar and bid sizes ───────────────────────────────────
def test_timeline_skips_weekends():
    t = {x["event"]: x["date"] for x in timeline(date(2026, 12, 17), date(2026, 12, 18))}  # closes on a Friday
    assert t["Allotment"] == "2026-12-21" and t["Listing"] == "2026-12-23"


def test_lot_table_categories():
    rows = {r["category"]: r for r in lot_table(35, 425, "Mainboard")}
    assert rows["Retail (max)"]["lots"] == 13 and rows["Retail (max)"]["amount"] == 193375
    assert rows["Small HNI (min)"]["lots"] == 14 and rows["Small HNI (max)"]["lots"] == 67 and rows["Big HNI (min)"]["lots"] == 68
    assert lot_table(1200, 95, "SME") == []


# ── SEBI documents ───────────────────────────────────────────
LISTING = """<table><tr role="row"><td>Dec 10, 2026</td><td><a href="https://www.sebi.gov.in/filings/public-issues/dec-2026/carlsberg-india-limited-rhp_104001.html" title="x">Carlsberg India Limited - RHP</a></td></tr>
<tr><td>Dec 09, 2026</td><td><a href="https://www.sebi.gov.in/filings/public-issues/dec-2026/carl-zeiss-limited-rhp_104000.html">Carl Zeiss Limited - RHP</a></td></tr></table>"""
FILING = """<title>&lt;a href= 'https://www.sebi.gov.in/sebi_data/commondocs/dec-2026/Carlsberg India - Abridged_p.pdf'&gt;</title>
<a href='../../../web/?file=https://www.sebi.gov.in/sebi_data/attachdocs/dec-2026/1797000000000.pdf'>View</a>"""


def test_sebi_finds_the_rhp_and_abridged_prospectus():
    def fetch(url):
        return LISTING if "HomeAction" in url else FILING
    found, notes = sebi.find_documents("Carlsberg India Limited", fetch, post=None)
    kinds = {d["kind"]: d for d in found}
    assert kinds["RHP"]["url"].endswith("1797000000000.pdf") and kinds["RHP"]["filed"] == "2026-12-10"
    assert "Abridged" in kinds and "%20" in kinds["Abridged"]["url"]
    assert sebi.match_score("Carlsberg India Limited", "Carl Zeiss Limited - RHP") < 0.75


def test_sebi_reports_when_nothing_matches():
    found, notes = sebi.find_documents("Unknown Widgets Limited", lambda url: LISTING, post=None)
    assert found == [] and "paste a link" in notes[-1]


# ── GMP ──────────────────────────────────────────────────────
DDG = """<a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.ipowatch.in%2Fcarlsberg-gmp%2F&amp;rut=x">Carlsberg India IPO GMP</a>
<a class="result__snippet" href="#">Carlsberg India IPO GMP today is ₹45, price band ₹404-425.</a>
<a rel="nofollow" class="result__a" href="https://www.investorgain.com/gmp/carlsberg/">Carlsberg GMP live</a>
<a class="result__snippet" href="#">Live grey market premium.</a>
<a rel="nofollow" class="result__a" href="https://www.youtube.com/watch?v=1">Video</a>"""
PAGE = "<html><body><table><tr><td>Carlsberg India IPO</td><td>₹425</td><td>₹50 (11.76%)</td></tr></table></body></html>"


def test_search_results_parsed_from_duckduckgo_and_bing():
    rows = gmp.parse_ddg(DDG)
    assert rows[0]["url"] == "https://www.ipowatch.in/carlsberg-gmp/" and "₹45" in rows[0]["snippet"]
    bing = '<li class="b_algo"><h2><a href="https://a.com/x">T</a></h2><p>Carlsberg India IPO GMP ₹47</p></li>'
    assert gmp.parse_bing(bing) == [{"url": "https://a.com/x", "title": "T", "snippet": "Carlsberg India IPO GMP ₹47"}]


def test_gmp_median_across_sources_with_sanity_checks():
    fetched = []

    def fetch(url):
        fetched.append(url)
        return PAGE

    out = gmp.lookup_gmp("Carlsberg India Limited", 425, search=lambda q: gmp.parse_ddg(DDG), fetch=fetch,
                         use_theipolist=False)
    assert out["gmp"] == 47.5 and out["count"] == 2 and out["est_listing"] == 472.5
    assert {s["domain"] for s in out["sources"]} == {"ipowatch.in", "investorgain.com"}
    assert not any("youtube" in u for u in fetched)
    # the issue price itself, a year, or a percentage that doesn't fit the price are not GMP
    assert gmp.extract_gmp("Carlsberg India IPO GMP ₹425", "Carlsberg India", 425) == []
    assert gmp.extract_gmp("Carlsberg India IPO ₹50 (40%)", "Carlsberg India", 425) == []


@pytest.fixture(autouse=True)
def _fresh_gmp_cache():
    gmp.clear_cache()
    yield
    gmp.clear_cache()


THEIPOLIST_HOME = """<html><body><h2>Open now</h2><table><tr><th>IPO</th><th>Bidding</th><th>Price</th><th>GMP</th><th>Subscribed</th></tr>
<tr><td><a href="/ipo-details/carlsberg-india">Carlsberg India</a><span>Mainboard</span></td><td>17-21 Dec 2026</td><td>₹404–425</td>
<td><b>+₹86</b><small>20.24% of price</small></td><td>2.32×</td></tr>
<tr><td>Hotel Polo Towers<span>Mainboard</span></td><td>17-21 Dec 2026</td><td>₹255–268</td><td>No GMP</td><td>0.09×</td></tr>
<tr><td>Krishna Buildspace<span>SME</span></td><td>22-24 Dec 2026</td><td>₹130 – ₹136</td><td>-₹4<small>-2.94% of price</small></td><td></td></tr>
</table></body></html>"""


def test_theipolist_is_the_first_gmp_source():
    fetched = []

    def fetch(url):
        fetched.append(url)
        if url == gmp.THEIPOLIST:
            return THEIPOLIST_HOME
        raise OSError("not found")

    out = gmp.lookup_gmp("Carlsberg India Limited", 425, search=lambda q: [], fetch=fetch)
    assert out["gmp"] == 86 and out["gmp_pct"] == 20.24 and out["est_listing"] == 511
    assert out["sources"][0]["domain"] == "theipolist.in"
    neg = gmp.lookup_gmp("Krishna Buildspace Limited", 136, search=lambda q: [], fetch=fetch)
    assert neg["gmp"] == -4
    none = gmp.lookup_gmp("Hotel Polo Towers Limited", 268, search=lambda q: [], fetch=fetch)
    assert none["gmp"] is None and "no GMP" in none["note"]
    assert fetched.count(gmp.THEIPOLIST) == 1  # the home page is fetched once for every IPO
    gmp.lookup_gmp("Not Listed There Limited", 100, search=lambda q: [], fetch=fetch)
    assert fetched[-1] == gmp.THEIPOLIST + "ipo-details/not-listed-there"


def test_no_gmp_found_is_reported_not_guessed():
    out = gmp.lookup_gmp("Carlsberg India Limited", 425, search=lambda q: [], fetch=lambda u: "")
    assert out["gmp"] is None and "No GMP" in out["note"]


# ── offer document sections ──────────────────────────────────
def doc_pages():
    toc = "TABLE OF CONTENTS\nRISK FACTORS 30\nOBJECTS OF THE OFFER 90\nBASIS FOR OFFER PRICE 110\nOUR BUSINESS 150\nOUTSTANDING LITIGATION 400"
    pages = [toc, "DEFINITIONS\nsome terms"]
    pages += ["SECTION II – RISK FACTORS\nWe depend on a few customers.\n" + "risk text " * 50]
    pages += ["RISK FACTORS\nmore risks " * 20]
    pages += ["OBJECTS OF THE OFFER\nRepayment of borrowings ₹200 crore.\n12"]
    pages += ["BASIS FOR OFFER PRICE\nP/E 39.9 at the upper band; peers trade at 55x."]
    pages += ["OUR BUSINESS\nWe brew beer in seven breweries."]
    pages += ["OUTSTANDING LITIGATION AND MATERIAL DEVELOPMENTS\nTax cases of ₹12 crore."]
    return pages


def test_sections_found_by_heading_and_toc_skipped():
    s = docs.split_sections(doc_pages())
    assert set(s) == {"risks", "objects", "valuation", "business", "litigation"}
    assert s["risks"].startswith("SECTION II") and "more risks" in s["risks"]
    assert "Repayment of borrowings" in s["objects"] and "\n12" not in s["objects"]  # page numbers dropped
    assert "TABLE OF CONTENTS" not in " ".join(s.values())


def test_unstructured_document_falls_back_to_its_start():
    s = docs.split_sections(["Some abridged prospectus text " * 20, "page two"])
    assert list(s) == ["document"]


def test_unwrap_sebi_viewer_link():
    assert docs.unwrap("https://www.sebi.gov.in/web/?file=https://www.sebi.gov.in/sebi_data/attachdocs/x.pdf") == \
        "https://www.sebi.gov.in/sebi_data/attachdocs/x.pdf"


def test_pdf_text_is_read(tmp_path):
    canvas = pytest.importorskip("reportlab.pdfgen.canvas")
    path = tmp_path / "rhp.pdf"
    c = canvas.Canvas(str(path))
    for page in doc_pages():
        y = 800
        for line in page.splitlines():
            c.drawString(40, y, line[:100])
            y -= 14
        c.showPage()
    c.save()
    out = docs.prepare(None, tmp_path, upload=path)
    assert out["pages"] == len(doc_pages()) and "objects" in out["sections"]


# ── service ──────────────────────────────────────────────────
def make_service(db, settings, engine=None, ai=True, gmp_value=45.0):
    calls = []

    def lookup(company, price):
        calls.append(company)
        return {"gmp": gmp_value, "gmp_pct": round(gmp_value / price * 100, 2) if price and gmp_value else None,
                "sources": [{"domain": "ipowatch.in", "gmp": gmp_value}], "est_listing": price + gmp_value if price and gmp_value else None}

    svc = IpoService(db, settings, engine, ai_configured=ai, get_json=fake_nse(),
                     sebi_fetch=lambda url: LISTING if "HomeAction" in url else FILING, sebi_post=None,
                     gmp_lookup=lookup, today=lambda: TODAY)
    svc.gmp_calls = calls
    return svc


def test_refresh_stores_list_details_and_gmp(db, settings):
    svc = make_service(db, settings)
    out = svc.refresh()
    assert out["status"] == "ok" and out["ipos"] == 3 and out["gmp"]["looked_up"] == 3
    rows = svc.list()
    assert [r["status"] for r in rows] == ["open", "open", "upcoming"]
    d = svc.detail("CARLSBERG-EQ")
    assert d["lot_size"] == 35 and d["subscription"]["nii"] == 5.44 and d["details"]["documents"][0]["kind"] == "RHP"
    assert d["lot_table"][1]["lots"] == 13 and d["gmp"]["gmp"] == 45.0
    # GMP is not looked up again within three hours
    svc.refresh()
    assert len(svc.gmp_calls) == 3


def test_ipos_that_left_the_list_are_closed_then_hidden(db, settings):
    svc = make_service(db, settings)
    svc.refresh(with_gmp=False)
    svc._get_json = lambda path: []
    svc._today = lambda: TODAY + timedelta(days=10)
    svc.refresh(with_gmp=False)
    assert {r["status"] for r in svc.list()} == {"closed"}
    svc._today = lambda: TODAY + timedelta(days=40)
    assert svc.list() == []


def test_ai_analysis_uses_found_documents(db, settings, monkeypatch):
    engine = FakeIndiaEngine()
    svc = make_service(db, settings, engine)
    svc.refresh(with_gmp=False)
    seen = {}

    def fake_prepare(main, data_dir, abridged=None, upload=None, download=None):
        seen.update(main=main, abridged=abridged)
        return {"sections": {"risks": "We depend on a few customers."}, "pages": 420, "found": ["risks"], "notes": [], "chars": 30}

    monkeypatch.setattr("backend.ipo.service.docs_mod.prepare", fake_prepare)
    out = svc.analyse("CARLSBERG-EQ")
    assert out == {"verdict": "APPLY FOR LISTING GAINS", "confidence": 62}
    assert seen["main"].endswith("RHP_CARLSBERG.pdf")  # NSE's RHP link came first
    payload = engine.calls[-1]["ipo"]
    assert payload["company"] == "Carlsberg India Limited" and payload["market"]["price_band"] == [404, 425]
    assert payload["market"]["gmp"]["gmp_rupees"] == 45.0 and "unofficial" in payload["market"]["gmp"]["note"]
    a = svc.detail("CARLSBERG-EQ")["analysis"]
    assert a["verdict"] == "APPLY FOR LISTING GAINS" and a["result"]["document"]["pages"] == 420
    assert svc.list()[0]["ai"]["verdict"] == "APPLY FOR LISTING GAINS"


def test_ai_analysis_finds_documents_on_sebi_when_none_known(db, settings, monkeypatch):
    svc = make_service(db, settings, FakeIndiaEngine())
    svc.refresh(with_gmp=False)
    seen = {}
    monkeypatch.setattr("backend.ipo.service.docs_mod.prepare",
                        lambda main, d, abridged=None, upload=None, download=None: seen.update(main=main, abridged=abridged)
                        or {"sections": {"x": "y"}, "pages": 1, "found": ["x"], "notes": [], "chars": 1})
    db.execute("UPDATE ipos SET company = 'Carlsberg India Limited' WHERE ipo_id = 'NEWCO-EQ'")
    svc.analyse("NEWCO-EQ")
    assert seen["main"].endswith("1797000000000.pdf") and "Abridged" in seen["abridged"]


def test_ai_failure_is_reported_and_nothing_stored(db, settings, monkeypatch):
    class Failing(FakeIndiaEngine):
        def ipo_analyze(self, payload):
            return {"ok": False, "ai_failed": "quota", "error": "daily free AI quota used up"}

    svc = make_service(db, settings, Failing())
    svc.refresh(with_gmp=False)
    monkeypatch.setattr("backend.ipo.service.docs_mod.prepare",
                        lambda *a, **k: {"sections": {"x": "y"}, "pages": 1, "found": ["x"], "notes": [], "chars": 1})
    with pytest.raises(RuntimeError, match="quota"):
        svc.analyse("CARLSBERG-EQ")
    assert svc.detail("CARLSBERG-EQ")["analysis"] is None


# ── API ──────────────────────────────────────────────────────
@pytest.fixture
def client(db, settings):
    engine = FakeIndiaEngine()
    refresher = Refresher(db, settings, source_provider=lambda: (lambda info: [FakeSource("yfinance", {})]),
                          actions_source=FakeSource("yf"), metadata_fetch=None, today=lambda: TODAY)
    svc = make_service(db, settings, engine, ai=False)
    app = create_app(settings, db, refresher, start_scheduler=False, india_engine=engine, ipo=svc)
    with TestClient(app) as c:
        yield c


def test_ipo_api(client):
    first = client.get("/api/ipos", auth=AUTH).json()  # starts a background refresh when stale
    for _ in range(100):
        d = client.get("/api/ipos", auth=AUTH).json()
        if not d["refreshing"] and d["ipos"]:
            break
        time.sleep(0.05)
    assert "ipos" in first and len(d["ipos"]) == 3 and d["last_refresh"]["status"] == "ok" and "gmp_running" in d
    det = client.get("/api/ipos/carlsberg-eq", auth=AUTH).json()
    assert det["company"] == "Carlsberg India Limited" and det["timeline"]
    assert client.get("/api/ipos/NOPE-EQ", auth=AUTH).status_code == 404
    assert client.post("/api/ipos/CARLSBERG-EQ/analyse", auth=AUTH, json={}).status_code == 400  # no AI key
    assert client.post("/api/ipos/CARLSBERG-EQ/documents", auth=AUTH, json={"url": "file:///etc/passwd"}).status_code == 400
    docs_ = client.post("/api/ipos/CARLSBERG-EQ/documents", auth=AUTH, json={"url": "https://x.in/rhp.pdf"}).json()["documents"]
    assert docs_[0]["url"] == "https://x.in/rhp.pdf"
    assert client.post("/api/ipos/CARLSBERG-EQ/gmp", auth=AUTH).json()["started"]


# ── regressions from real use ────────────────────────────────
def test_engine_client_sends_dates_as_text(monkeypatch):
    """httpx's own JSON encoder raised TypeError on a date, so every IPO analysis failed before the engine."""
    import httpx

    from engines.india_vibe.client import IndiaEngine

    sent = {}

    class R:
        status_code = 200

        def json(self):
            return {"ok": True}

    def fake_post(url, content=None, headers=None, timeout=None, **kw):
        sent.update(url=url, body=json.loads(content), headers=headers)
        return R()

    monkeypatch.setattr(httpx, "post", fake_post)
    eng = IndiaEngine.__new__(IndiaEngine)
    eng.port, eng.token, eng.timeout, eng._error = 9, "t", 30.0, None
    eng._ready = __import__("threading").Event()
    eng._ready.set()
    eng.proc = type("P", (), {"poll": lambda self: None})()
    eng._start_if_installed_since = lambda: None
    assert eng.ipo_analyze({"company": "X", "market": {"open_date": date(2026, 12, 17)}}) == {"ok": True}
    assert sent["body"]["market"]["open_date"] == "2026-12-17" and sent["url"].endswith("/ipo/analyze")


@pytest.fixture
def web(tmp_path):
    """A tiny local web server: a SEBI-like filing page that links the PDF, and the PDF itself."""
    import http.server
    import threading

    pdf = b"%PDF-1.4\n" + b"x" * 5000
    pages = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body, ctype = pages.get(self.path, (b"not found", "text/plain"))
            self.send_response(200 if self.path in pages else 404)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    base = f"http://127.0.0.1:{srv.server_port}"
    pages["/rhp.pdf"] = (pdf, "application/pdf")
    pages["/filing.html"] = (f"<html><title>Carlsberg - RHP</title><a href='{base}/web/?file={base}/rhp.pdf'>View</a>"
                             f"<a href='/docs/Carlsberg%20-%20Abridged_p.pdf'>AP</a></html>".encode(), "text/html")
    pages["/empty.html"] = (b"<html><p>No documents here</p></html>", "text/html")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield base
    srv.shutdown()


def test_a_web_page_link_is_followed_to_its_pdf(web, tmp_path):
    with pytest.raises(docs.NotAPdf):
        docs.download_pdf(f"{web}/filing.html", tmp_path)
    assert not list(tmp_path.glob("*.part"))  # nothing left behind (the cleanup crashed on Windows)
    path, abridged, used = docs.fetch_document(f"{web}/filing.html", tmp_path)
    assert path.read_bytes().startswith(b"%PDF-") and used == f"{web}/rhp.pdf"
    assert abridged.endswith("Carlsberg%20-%20Abridged_p.pdf")
    with pytest.raises(ValueError, match="no PDF on it"):
        docs.fetch_document(f"{web}/empty.html", tmp_path)
    with pytest.raises(ValueError, match="404"):
        docs.download_pdf(f"{web}/missing.pdf", tmp_path)


def test_empty_gmp_is_retried_sooner_and_refresh_button_forces(db, settings):
    svc = make_service(db, settings, gmp_value=None)
    svc.refresh()
    assert len(svc.gmp_calls) == 3
    svc.refresh()
    assert len(svc.gmp_calls) == 3  # within 30 minutes: not again
    db.execute("UPDATE ipo_gmp SET fetched_at = fetched_at - INTERVAL 31 MINUTE")
    svc.refresh()
    assert len(svc.gmp_calls) == 6  # nothing found last time: tried again after 30 minutes
    svc.refresh(force_gmp=True)
    assert len(svc.gmp_calls) == 9
