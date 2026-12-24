"""Runs inside vendor/.venv-india against the real india-trade-cli code. Network calls fail in CI; the analysts
handle that, and the technical analyst works fully from the prices we inject."""
import json
import os
import sys
from pathlib import Path
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from engines.india_vibe import service


def bars(n=520, seed=3, drift=0.001):
    rng = np.random.default_rng(seed)
    days = pd.bdate_range(end=date.today(), periods=n)
    close = 1500 * np.cumprod(1 + drift + rng.normal(0, 0.012, n))
    return [{"date": d.date().isoformat(), "open": c * 0.998, "high": c * 1.01, "low": c * 0.99, "close": c,
             "volume": 1e6 * (1 + rng.random())} for d, c in zip(days, close)]


class FakeLLM:
    def __init__(self):
        self.prompts = []

    def chat(self, messages, stream=False, **kw):
        text = messages[-1]["content"]
        self.prompts.append(text)
        if "synth" in text.lower() or "fund manager" in text.lower():
            return "VERDICT: BUY\nCONFIDENCE: 72%\nSTRATEGY: Delivery buy on dips\nRATIONALE: uptrend intact"
        return "WINNER: BULL\nArgument based on the analyst data."


@pytest.fixture(scope="module", autouse=True)
def locked():
    import os
    os.environ["AI_MIN_INTERVAL_SECONDS"] = "0"
    status = service.lock_down()
    service.install_price_injection()
    return status


def test_lockdown_blocks_brokers_and_fno_lots(locked):
    import brokers.session as session
    from engine import trader

    assert locked == {"brokers": 0, "fno_lot_sizes": 0}
    with pytest.raises(PermissionError):
        session.login("zerodha")
    with pytest.raises(PermissionError):
        session.register_broker("zerodha", object())
    with pytest.raises(RuntimeError):
        session.get_broker()  # nothing connected, so their data layer falls back to market data only
    assert trader.LOT_SIZES == {}


def test_registry_has_no_options_broker_or_destructive_tools():
    rep = service.registry_report(service.build_equity_registry([]))
    assert rep["options_tools"] == [] and rep["broker_tools"] == [] and rep["destructive_tools"] == []
    assert "technical_analyse" in rep["tools"] and "get_holdings" in rep["tools"]
    assert "get_pcr" not in rep["tools"] and "get_options_chain" not in rep["tools"]


def test_injected_prices_feed_their_technical_analysis():
    from analysis.technical import analyse

    service._PRICE_OVERRIDE["TESTCO"] = service.bars_to_frame(bars())
    try:
        snap = analyse("TESTCO")
    finally:
        service._PRICE_OVERRIDE.clear()
    assert snap.ltp > 0 and snap.verdict != "INSUFFICIENT DATA" and snap.sma200 > 0


def test_quick_analysis_runs_six_equity_analysts():
    res = service.analyze({"symbol": "TESTCO", "bars": bars(), "holdings": [{"symbol": "TESTCO", "quantity": 10, "avg_cost": 1400}],
                           "capital": 500000, "sector": "Technology", "industry": "Information Technology Services"})
    names = [a["analyst"] for a in res["analysts"]]
    assert names == list(service.EQUITY_ANALYSTS) and "Options" not in names
    tech = res["analysts"][0]
    assert tech["error"] is None and tech["verdict"] in ("BULLISH", "BEARISH", "NEUTRAL")
    assert res["ltp"] > 0 and res["deep"] is False
    assert "Options" not in res["scorecard"]["scores"]
    sector = next(a for a in res["analysts"] if a["analyst"] == "Sector Rotation")
    assert not any("mapping not available" in p for p in sector["key_points"])
    json.dumps(res)  # fully serialisable


def test_deep_analysis_uses_their_debate_and_synthesis():
    llm = FakeLLM()
    res = service.analyze({"symbol": "TESTCO", "bars": bars(), "capital": 500000, "deep": True},
                          llm_factory=lambda reg: (llm, llm))
    assert res["deep"] is True, res["notes"]
    assert res["verdict"] == "BUY" and res["confidence"] == 72
    assert res["debate"]["winner"] in ("BULL", "BEAR", "")
    assert llm.prompts, "the LLM was never called"
    for plan in res["trade_plans"].values():
        assert not service.is_fno_plan(plan)
    json.dumps(res)


def test_deep_without_ai_key_degrades_to_quick():
    def no_llm(reg):
        raise RuntimeError("GEMINI_API_KEY not set")

    res = service.analyze({"symbol": "TESTCO", "bars": bars(), "deep": True}, llm_factory=no_llm)
    assert res["deep"] is False and any("AI model not available" in n for n in res["notes"])


def test_fno_plan_detection():
    assert service.is_fno_plan({"legs": [{"instrument": "TESTCO 1500 CE DEC", "exchange": "NFO"}]})
    assert not service.is_fno_plan({"legs": [{"instrument": "TESTCO", "exchange": "NSE", "product": "CNC"}]})


def test_sector_key_mapping():
    assert service.sector_key("Financial Services", "Banks - Regional") == "BANK"
    assert service.sector_key("Financial Services", "Insurance - Life") == "FINANCE"
    assert service.sector_key("Technology", "Information Technology Services") == "IT"
    assert service.sector_key("Healthcare", "Drug Manufacturers - Specialty & Generic") == "PHARMA"
    assert service.sector_key("Consumer Cyclical", "Auto Manufacturers") == "AUTO"
    assert service.sector_key("Industrials", "Engineering & Construction") is None


def test_http_service_requires_token_and_exposes_only_its_routes():
    from fastapi.testclient import TestClient

    app = service.create_app("secret", llm_factory=lambda reg: (FakeLLM(), FakeLLM()))
    routes = sorted(r.path for r in app.routes if hasattr(r, "methods"))
    assert routes == ["/analyze", "/health", "/ipo/analyze"]
    c = TestClient(app)
    assert c.get("/health").status_code == 401
    h = c.get("/health", headers={"X-Engine-Token": "secret"}).json()
    assert h["brokers_connected"] == 0 and h["fno_lot_sizes"] == 0 and h["options_tools"] == []
    r = c.post("/analyze", json={"symbol": "TESTCO", "bars": bars()}, headers={"X-Engine-Token": "secret"})
    assert r.status_code == 200 and len(r.json()["analysts"]) == 6


def test_corrections_fix_fundamental_scale_and_missing_data():
    from agent.multi_agent import AnalystReport, compute_scorecard

    raw = [
        AnalystReport("Technical", "NEUTRAL", 20, 20, ["RSI 55"], {"ltp": 100}),
        AnalystReport("Fundamental", "NEUTRAL", 50, 50, ["Overall: NEUTRAL"], {}),             # nothing loaded
        AnalystReport("News & Macro", "BEARISH", 40, -30, ["Breadth: Weak (0.0 A/D)"], {"breadth": {}}),
        AnalystReport("Sentiment", "NEUTRAL", 30, 0, [], {"flow_signal": "NEUTRAL"}),
    ]
    assert compute_scorecard(raw).verdict == "BUY"            # their scorecard: a BUY made of missing data
    fixed, notes = service.corrected_reports(raw)
    assert [r.verdict for r in fixed] == ["NEUTRAL", "UNAVAILABLE", "UNAVAILABLE", "UNAVAILABLE"]
    assert compute_scorecard(fixed).verdict == "BUY"           # Technical alone at +20
    assert compute_scorecard(fixed).scores == {"Technical": 20}
    good = AnalystReport("Fundamental", "BULLISH", 80, 80, ["PE 20"], {"pe": 20.0, "roe": 22.0})
    (g,), _ = service.corrected_reports([good])
    assert g.score == 60.0 and g.verdict == "BULLISH"
    assert raw[1].verdict == "NEUTRAL"                         # originals untouched


def test_missing_vix_is_not_called_low():
    from agent.multi_agent import AnalystReport

    r = AnalystReport("Risk Manager", "NEUTRAL", 70, 0, ["VIX: 0.0 — Low. Good for directional trades", "Max risk"], {"vix": 0.0})
    (fixed,), notes = service.corrected_reports([r])
    assert fixed.key_points[0] == "VIX: unavailable" and "VIX unavailable" in notes[0]


def test_no_empty_enum_values_reach_the_ai():
    reg = service.build_equity_registry([])
    found = []

    def walk(node, path):
        if isinstance(node, dict):
            if "" in (node.get("enum") or []):
                found.append(path)
            for k, v in node.items():
                walk(v, f"{path}.{k}")
        elif isinstance(node, list):
            for i, v in enumerate(node):
                walk(v, f"{path}[{i}]")

    for name, tool in reg._tools.items():
        walk(tool["parameters"], name)
    assert found == []
    assert "provider" in reg._tools["web_search"]["parameters"]["properties"]   # kept, just valid now
    llm_reg = service.build_llm_registry(reg)
    assert sorted(llm_reg.names) == sorted(n for n in service.LLM_TOOLS if n in reg.names)


class ScriptedLLM:
    def __init__(self, replies):
        self.replies, self.calls, self.prompts = list(replies), 0, []

    def chat(self, messages, stream=False, **kw):
        self.calls += 1
        self.prompts.append(messages[-1]["content"] if messages else "")
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def test_resilient_llm_retries_rate_limits_and_rejects_error_text():
    ok = service.ResilientLLM(ScriptedLLM(["[Gemini error: 429 RESOURCE_EXHAUSTED rate]", "fine"]), min_interval=0, waits=(0, 0))
    assert ok.chat([{"role": "user", "content": "x"}]) == "fine" and ok.inner.calls == 2
    bad = service.ResilientLLM(ScriptedLLM(["[Gemini error: 400 INVALID_ARGUMENT. enum cannot be empty]"]), min_interval=0, waits=(0, 0))
    with pytest.raises(service.LLMFailure) as e:
        bad.chat([{"role": "user", "content": "x"}])
    assert e.value.kind == "error"
    quota = service.ResilientLLM(ScriptedLLM(["[Gemini error: 429 Quota exceeded: GenerateRequestsPerDayPerProjectPerModel-FreeTier]"]), min_interval=0, waits=(0, 0))
    with pytest.raises(service.LLMFailure) as e:
        quota.chat([{"role": "user", "content": "x"}])
    assert e.value.kind == "quota"
    boom = service.ResilientLLM(ScriptedLLM([RuntimeError("503 UNAVAILABLE"), RuntimeError("503 UNAVAILABLE"), RuntimeError("503 UNAVAILABLE")]), min_interval=0, waits=(0, 0))
    with pytest.raises(service.LLMFailure) as e:
        boom.chat([{"role": "user", "content": "x"}])
    assert e.value.kind == "rate" and boom.inner.calls == 3


def test_retired_model_is_reported_once_not_retried(monkeypatch):
    monkeypatch.setenv("AI_MODEL", "gemini-2.5-flash")
    gone = service.ResilientLLM(ScriptedLLM(["[Gemini error: 404 NOT_FOUND. {'error': {'code': 404, 'message': "
                                             "'This model models/gemini-2.5-flash is no longer available to new users.'}}]"] * 3),
                                min_interval=0, waits=(0, 0))
    with pytest.raises(service.LLMFailure) as e:
        gone.chat([{"role": "user", "content": "x"}])
    assert e.value.kind == "model" and gone.inner.calls == 1
    assert "AI_MODEL=gemini-3.5-flash-lite" in str(e.value)


def test_failed_ai_stores_no_fake_verdict():
    llm = service.ResilientLLM(ScriptedLLM(["[Gemini error: 400 INVALID_ARGUMENT]"] * 10), min_interval=0, waits=())
    res = service.analyze({"symbol": "TESTCO", "bars": bars(), "deep": True}, llm_factory=lambda reg: (llm, llm))
    assert res["deep"] is False and res.get("verdict") is None and res["ai_failed"] == "error"
    assert any("AI debate failed" in n for n in res["notes"])
    assert len(res["analysts"]) == 6


def test_console_symbols_do_not_crash_on_a_windows_code_page(tmp_path):
    """Windows writes a redirected stdout in cp1252; india-trade-cli prints a gear before each tool call."""
    import subprocess

    env = {**os.environ, "PYTHONIOENCODING": "cp1252", "TRADING_PLATFORM_HOME": str(tmp_path),
           "PYTHONPATH": str(Path(service.__file__).resolve().parents[2])}
    env.pop("PYTHONUTF8", None)
    code = ("import engines.india_vibe.service\n"
            "from agent.core import _print_tool_call\n"
            "_print_tool_call('get_stock_news', {'symbol': 'TCS'})\n"
            "print('\\u2699 \\u20b9 \\U0001F4C8 ok')")
    out = subprocess.run([sys.executable, "-c", code], cwd=str(service.ENGINE_DIR), env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)
    assert out.returncode == 0, out.stdout.decode("utf-8", "replace")[-500:]
    assert b"ok" in out.stdout


# ── IPO analysis ─────────────────────────────────────────────
IPO_REQ = {"company": "Carlsberg India Limited", "sections": {"risks": "We depend on a few customers.", "objects": "100% OFS."},
           "labels": {"risks": "Risk factors", "objects": "Objects of the offer"},
           "market": {"price_band": [404, 425], "gmp": {"gmp_rupees": 45, "note": "unofficial"}}}


def test_ipo_analysis_runs_facts_bull_bear_verdict():
    from engines.india_vibe import ipo

    llm = ScriptedLLM(['```json\n{"business": "Brews beer", "issue": {"type": "OFS", "ofs_cr": 3672.8}, "red_flags": ["100% OFS"]}\n```',
                       "BULL: strong brand, ROCE 54%.", "BEAR: 100% OFS, P/E 40.",
                       'Here you go: {"verdict": "apply for listing gains", "confidence": 140, "listing_view": "Positive", '
                       '"long_term_view": "Neutral", "summary": "ok", "winner": "DRAW",}'])
    out = ipo.analyze_ipo(IPO_REQ, llm)
    assert out["facts"]["issue"]["ofs_cr"] == 3672.8 and out["bull"].startswith("BULL") and out["bear"].startswith("BEAR")
    assert out["verdict"]["verdict"] == "APPLY FOR LISTING GAINS" and out["verdict"]["confidence"] == 100
    assert llm.calls == 4
    assert "Risk factors" in llm.prompts[0] and "100% OFS." in llm.prompts[0] and "unofficial" in llm.prompts[0]


def test_ipo_unreadable_verdict_is_flagged_not_invented():
    from engines.india_vibe import ipo

    out = ipo.analyze_ipo(IPO_REQ, ScriptedLLM(["not json", "bull", "bear", "I think it's fine"]))
    assert out["verdict"]["verdict"] is None and "could not be read" in out["verdict"]["note"]
    assert "did not return structured facts" in out["facts"]["note"]


def test_ipo_endpoint_reports_ai_failure_and_validates_input():
    from fastapi.testclient import TestClient

    failing = lambda: service.ResilientLLM(ScriptedLLM(["[Gemini error: 429 Quota exceeded PerDay]"]), min_interval=0, waits=())
    c = TestClient(service.create_app("secret", llm_factory=lambda reg: (FakeLLM(), FakeLLM()), ipo_llm_factory=failing))
    h = {"X-Engine-Token": "secret"}
    assert c.post("/ipo/analyze", json=IPO_REQ).status_code == 401
    assert c.post("/ipo/analyze", json={"company": "X"}, headers=h).status_code == 422
    r = c.post("/ipo/analyze", json=IPO_REQ, headers=h).json()
    assert r["ok"] is False and r["ai_failed"] == "quota"


def test_text_only_removes_tools_and_sets_the_prompt():
    class Reg:
        def openai_schema(self):
            return [{"type": "function"}]

    class Prov:
        _tools_schema = ["tool"]
        registry = Reg()
        system_prompt = "trading assistant"

    p = service.text_only(Prov(), "IPO analyst")
    assert p._tools_schema == [] and p.system_prompt == "IPO analyst" and not p.registry.openai_schema()


def test_empty_ai_answer_is_retried_once_then_reported():
    class Empty:
        calls = 0

        def chat(self, messages, stream=False, **kw):
            self.calls += 1
            raise TypeError("'NoneType' object is not iterable")

    e = Empty()
    llm = service.ResilientLLM(e, min_interval=0, waits=(0, 0))
    with pytest.raises(service.LLMFailure) as err:
        llm.chat([{"role": "user", "content": "x"}])
    assert e.calls == 3 and err.value.kind == "error" and "empty answer" in str(err.value)
