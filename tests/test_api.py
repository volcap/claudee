import time
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from backend.api.app import create_app
from backend.data.fyers_auth import FyersAuth
from backend.ingest.zerodha import ZerodhaClient
from backend.pipeline.refresh import Refresher
from tests.conftest import TODAY, FakeSource, make_bars
from tests.fake_engine import FakeIndiaEngine
from tests.test_ingest import FakeKite

AUTH = ("me", "pw")


class FakeFyersSession:
    def __init__(self, **kw):
        self.kw, self.code = kw, None

    def generate_authcode(self):
        return f"https://api-t1.fyers.in/api/v3/generate-authcode?client_id={self.kw['client_id']}&state={self.kw['state']}"

    def set_token(self, code):
        self.code = code

    def generate_token(self):
        return {"s": "ok", "access_token": "fy-tok"} if self.code == "good" else {"s": "error", "message": "invalid auth code"}


@pytest.fixture
def engine():
    return FakeIndiaEngine()


@pytest.fixture
def client(db, settings, two_years_ago, engine):
    series = {"US:AAPL": make_bars(two_years_ago, TODAY), "US:MSFT": make_bars(two_years_ago, TODAY),
              "IN:INFY": make_bars(two_years_ago, TODAY), "IN:XYZ": make_bars(two_years_ago, TODAY)}
    zerodha = ZerodhaClient("key", "secret", db, kite_factory=FakeKite)
    refresher = Refresher(db, settings, source_provider=lambda: (lambda info: [FakeSource("yfinance", series)]),
                          zerodha=zerodha, actions_source=FakeSource("yf"), metadata_fetch=None, today=lambda: TODAY)
    app = create_app(settings, db, refresher,
                     zerodha_factory=lambda s, d: zerodha,
                     fyers_factory=lambda s, d: FyersAuth("APP-100", "sec", "http://127.0.0.1:8000/fyers/callback", d,
                                                          session_factory=FakeFyersSession),
                     start_scheduler=False, india_engine=engine)
    with TestClient(app) as c:
        yield c


def wait_for_run(client, run_id):
    for _ in range(100):
        run = client.get(f"/api/runs/{run_id}", auth=AUTH).json()
        if run["status"] != "running":
            return run
        time.sleep(0.05)
    raise AssertionError("run did not finish")


def test_auth_required(client):
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/status").status_code == 401
    assert client.get("/api/status", auth=("me", "wrong")).status_code == 401
    assert client.get("/", auth=AUTH).status_code == 200


def test_us_upload_refresh_and_gate(client):
    bad = client.post("/api/us-positions", auth=AUTH, files={"file": ("u.csv", b"symbol,quantity\nAAPL,-3\n")})
    assert bad.status_code == 422 and bad.json()["detail"]["errors"]
    ok = client.post("/api/us-positions", auth=AUTH,
                     files={"file": ("u.csv", b"symbol,quantity,avg_cost\nAAPL,5,150\nMSFT,2,300\n")})
    assert ok.json() == {"saved": 2, "symbols": ["AAPL", "MSFT"]}
    assert client.get("/api/gate", auth=AUTH).json()["passed"] is False  # nothing loaded yet

    run_id = client.post("/api/refresh?market=US", auth=AUTH).json()["run_id"]
    run = wait_for_run(client, run_id)
    assert run["status"] == "ok" and run["summary"]["loaded"] == 2

    holdings = client.get("/api/holdings", auth=AUTH).json()["holdings"]
    assert {h["symbol"] for h in holdings} == {"AAPL", "MSFT"}
    assert all(h["quality"] == "pass" and h["bars"] > 480 for h in holdings)
    assert client.get("/api/gate", auth=AUTH).json()["passed"] is True
    bars = client.get("/api/prices/US:AAPL?days=30", auth=AUTH).json()["bars"]
    assert 15 < len(bars) < 25
    assert client.post("/api/refresh?market=XX", auth=AUTH).status_code == 422


def test_zerodha_login_flow(client):
    r = client.get("/api/zerodha/login", auth=AUTH, follow_redirects=False)
    assert r.status_code == 307 and "kite.zerodha.com" in r.headers["location"]
    r = client.get("/zerodha/callback?request_token=req&status=success&action=login", auth=AUTH, follow_redirects=False)
    assert r.headers["location"] == "/?zerodha=connected"
    st = client.get("/api/status", auth=AUTH).json()["zerodha"]
    assert st["connected"] and st["user_id"] == "AB1234"
    assert {h["symbol"] for h in client.get("/api/holdings", auth=AUTH).json()["holdings"]} == {"INFY", "XYZ"}
    r = client.get("/zerodha/callback?status=cancelled", auth=AUTH, follow_redirects=False)
    assert r.headers["location"] == "/?zerodha=cancelled"


def test_fyers_login_checks_state(client):
    r = client.get("/api/fyers/login", auth=AUTH, follow_redirects=False)
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    bad = client.get("/fyers/callback?auth_code=good&state=forged", auth=AUTH, follow_redirects=False)
    assert bad.headers["location"] == "/?fyers=bad-state"
    ok = client.get(f"/fyers/callback?auth_code=good&state={state}&s=ok", auth=AUTH, follow_redirects=False)
    assert ok.headers["location"] == "/?fyers=connected"
    assert client.get("/api/status", auth=AUTH).json()["fyers"]["connected"] is True
    reused = client.get(f"/fyers/callback?auth_code=good&state={state}", auth=AUTH, follow_redirects=False)
    assert reused.headers["location"] == "/?fyers=bad-state"  # a state works once


def test_server_refuses_to_start_without_password(settings, db):
    settings.app_password = ""
    with pytest.raises(RuntimeError, match="APP_PASSWORD"):
        create_app(settings, db, start_scheduler=False, india_engine=FakeIndiaEngine())


def test_scheduler_jobs_from_config(db, settings):
    from backend.scheduler import build_scheduler

    refresher = Refresher(db, settings, source_provider=lambda: (lambda info: []), metadata_fetch=None)
    sched = build_scheduler(refresher, settings.yaml_config()["schedule"])
    jobs = {j.id: str(j.trigger) for j in sched.get_jobs()}
    assert set(jobs) == {"india_refresh", "us_refresh", "weekly_full"}
    assert "hour='16'" in jobs["india_refresh"] and "day_of_week='mon-fri'" in jobs["india_refresh"]


def test_india_analysis_after_refresh_and_phase2_gate(client, engine, settings):
    client.get("/zerodha/callback?request_token=req&status=success", auth=AUTH, follow_redirects=False)
    assert client.get("/api/gate2", auth=AUTH).json()["passed"] is False  # not analysed yet
    run = wait_for_run(client, client.post("/api/refresh?market=IN", auth=AUTH).json()["run_id"])
    assert run["summary"]["analysed"] == 2, run
    analyses = {a["symbol_id"]: a for a in client.get("/api/analysis", auth=AUTH).json()["analyses"]}
    assert set(analyses) == {"IN:INFY", "IN:XYZ"} and analyses["IN:INFY"]["views"]["long"]["view"]
    detail = client.get("/api/analysis/IN:INFY", auth=AUTH).json()
    assert len(detail["latest"]["result"]["analysts"]) == 6
    gate = client.get("/api/gate2", auth=AUTH).json()
    assert gate["passed"], gate
    assert client.get("/api/engines", auth=AUTH).json()["india"]["health"]["options_tools"] == []
    assert engine.started


def test_phase2_gate_catches_fno_plan(db, settings, two_years_ago):
    eng = FakeIndiaEngine(fno_plan=True)
    settings.gemini_api_key = "k"
    series = {"IN:INFY": make_bars(two_years_ago, TODAY), "IN:XYZ": make_bars(two_years_ago, TODAY)}
    zerodha = ZerodhaClient("key", "secret", db, kite_factory=FakeKite)
    refresher = Refresher(db, settings, source_provider=lambda: (lambda info: [FakeSource("yfinance", series)]),
                          zerodha=zerodha, actions_source=FakeSource("yf"), metadata_fetch=None, today=lambda: TODAY)
    app = create_app(settings, db, refresher, zerodha_factory=lambda s, d: zerodha, start_scheduler=False, india_engine=eng)
    with TestClient(app) as c:
        c.get("/zerodha/callback?request_token=req&status=success", auth=AUTH, follow_redirects=False)
        wait_for_run(c, c.post("/api/refresh?market=IN", auth=AUTH).json()["run_id"])
        gate = c.get("/api/gate2", auth=AUTH).json()
    assert not gate["passed"]
    assert any(ch["check"] == "no_fno_in_results" and ch["status"] == "fail" for ch in gate["checks"])


def test_deep_button_needs_ai_key(client):
    client.get("/zerodha/callback?request_token=req&status=success", auth=AUTH, follow_redirects=False)
    r = client.post("/api/analysis/IN:INFY/deep", auth=AUTH)
    assert r.status_code == 400 and "GEMINI_API_KEY" in r.json()["detail"]
    assert client.post("/api/analysis/US:AAPL/deep", auth=AUTH).status_code == 400


def test_quick_refresh_and_progress(client):
    assert "progress" in client.get("/api/status", auth=AUTH).json()
    r = client.post("/api/refresh?market=IN&ai=false", auth=AUTH).json()
    assert r["ai"] is False
    run = wait_for_run(client, r["run_id"])
    assert run["summary"]["ai"] is False and client.get("/api/status", auth=AUTH).json()["progress"] == {}
