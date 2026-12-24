import pytest
from datetime import timedelta

from backend.analysis.india_step import IndiaAnalysisStep
from backend.ingest.symbol_master import register_holdings
from backend.models import Holding, RefreshSummary
from tests.conftest import TODAY, make_bars
from tests.fake_engine import FakeIndiaEngine

SATURDAY = TODAY + timedelta(days=1)


def seed(db, two_years_ago, symbols=("INFY", "TCS")):
    hs = [Holding("IN", s, 10, 1000.0, "INR", "zerodha", "NSE") for s in symbols]
    register_holdings(db, hs)
    db.replace_positions("zerodha", hs)
    for s in symbols:
        db.upsert_prices(f"IN:{s}", make_bars(two_years_ago, TODAY), "fyers")
    return [f"IN:{s}" for s in symbols]


def run(step, ids, market="IN"):
    summary = RefreshSummary(kind="refresh_in")
    step(1, ids, summary, market)
    return summary


def test_first_run_is_deep_then_only_on_verdict_change(db, two_years_ago):
    ids = seed(db, two_years_ago)
    eng = FakeIndiaEngine()
    step = IndiaAnalysisStep(db, eng, ai_configured=True, today=lambda: TODAY)
    s = run(step, ids)
    assert (s.analysed, s.deep_analysed) == (2, 2)
    assert [c["deep"] for c in eng.calls] == [True, True]
    payload = eng.calls[0]
    assert payload["capital"] > 0 and len(payload["bars"]) > 480 and payload["holdings"][0]["symbol"] == "INFY"

    eng.calls.clear()
    eng.verdicts = {"TCS": "SELL"}
    s = run(step, ids)
    assert [c["deep"] for c in eng.calls] == ["if_changed", "if_changed"]
    assert [c["previous_verdict"] for c in eng.calls] == ["BUY", "BUY"]
    assert (s.analysed, s.deep_analysed) == (2, 1)  # only TCS changed
    latest = {a["symbol_id"]: a for a in db.latest_analyses()}
    assert latest["IN:INFY"]["deep"] is False and latest["IN:INFY"]["last_deep_verdict"] == "BUY"


def test_weekly_run_is_deep_and_budget_capped(db, two_years_ago):
    ids = seed(db, two_years_ago, ("A", "B", "C"))
    eng = FakeIndiaEngine()
    step = IndiaAnalysisStep(db, eng, {"deep": {"max_per_run": 2}}, ai_configured=True, today=lambda: SATURDAY)
    s = run(step, ids, market="ALL")
    assert [c["deep"] for c in eng.calls] == [True, True, False]
    assert s.deep_analysed == 2


def test_no_ai_key_means_quick_only(db, two_years_ago):
    ids = seed(db, two_years_ago)
    eng = FakeIndiaEngine()
    s = run(IndiaAnalysisStep(db, eng, ai_configured=False, today=lambda: TODAY), ids)
    assert all(c["deep"] is False for c in eng.calls) and s.analysed == 2
    assert any("GEMINI_API_KEY" in n for n in s.analysis_notes)


def test_engine_down_is_reported_once(db, two_years_ago):
    ids = seed(db, two_years_ago)
    s = run(IndiaAnalysisStep(db, FakeIndiaEngine(down=True), ai_configured=True, today=lambda: TODAY), ids)
    assert s.analysed == 0 and len(s.analysis_failed) == 2 and len(s.analysis_notes) == 1
    assert s.status == "partial"


def test_us_symbols_are_ignored(db, two_years_ago):
    eng = FakeIndiaEngine()
    s = run(IndiaAnalysisStep(db, eng, ai_configured=True, today=lambda: TODAY), ["US:AAPL"])
    assert eng.calls == [] and s.analysed == 0


@pytest.mark.parametrize("kind, word", [("quota", "paused"), ("model", "stopped")])
def test_quota_or_model_failure_stops_ai_for_the_run(db, two_years_ago, kind, word):
    ids = seed(db, two_years_ago, ("A", "B", "C"))

    class QuotaEngine(FakeIndiaEngine):
        def analyze(self, payload):
            res = super().analyze(payload)
            if payload["deep"]:
                res.update({"deep": False, "ai_failed": kind, "notes": [f"AI debate failed, no AI verdict stored: {kind}"]})
                for k in ("verdict", "confidence", "synthesis", "debate", "trade_plans"):
                    res.pop(k, None)
            return res

    eng = QuotaEngine()
    s = run(IndiaAnalysisStep(db, eng, ai_configured=True, today=lambda: TODAY), ids)
    assert [c["deep"] for c in eng.calls] == [True, False, False]
    assert s.analysed == 3 and s.deep_analysed == 0 and any(word in n for n in s.analysis_notes)


def test_fake_hold_results_are_demoted_on_start(tmp_path):
    from backend.storage.db import Database

    d = Database(tmp_path / "p.duckdb")
    d.save_analysis("IN:X", 1, "india-trade-cli", None, True, {"views": {}}, "BUY", "HOLD", 50, [],
                    {"synthesis": "[Gemini error: 400 INVALID_ARGUMENT]", "deep": True})
    d.save_analysis("IN:Y", 1, "india-trade-cli", None, True, {"views": {}}, "BUY", "BUY", 72, [],
                    {"synthesis": "VERDICT: BUY", "deep": True})
    d.close()
    d = Database(tmp_path / "p.duckdb")
    assert d.latest_analysis("IN:X", deep_only=True) is None
    assert d.latest_analysis("IN:Y", deep_only=True)["engine_verdict"] == "BUY"


def test_quick_refresh_runs_no_ai_debates(db, two_years_ago):
    ids = seed(db, two_years_ago)
    eng = FakeIndiaEngine()
    summary = RefreshSummary(kind="refresh_in", ai=False)
    IndiaAnalysisStep(db, eng, ai_configured=True, today=lambda: TODAY)(1, ids, summary, "IN")
    assert [c["deep"] for c in eng.calls] == [False, False] and summary.analysed == 2
    assert any("Quick refresh" in n for n in summary.analysis_notes)


def test_failed_debates_use_the_budget_and_stop_after_two(db, two_years_ago):
    ids = seed(db, two_years_ago, ("A", "B", "C", "D"))

    class Failing(FakeIndiaEngine):
        def analyze(self, payload):
            res = super().analyze(payload)
            if payload["deep"]:
                res.update({"deep": False, "ai_failed": "error", "notes": ["AI debate failed, no AI verdict stored: boom"]})
            return res

    eng = Failing()
    step = IndiaAnalysisStep(db, eng, ai_configured=True, today=lambda: TODAY)
    s = run(step, ids)
    assert [c["deep"] for c in eng.calls] == [True, True, False, False]
    assert any("two failures in a row" in n for n in s.analysis_notes)
    assert step.progress == {}


def test_saturday_catch_up_does_not_repeat_todays_debates(db, two_years_ago):
    from datetime import datetime, time as dtime, timezone

    from backend.models import IST

    ids = seed(db, two_years_ago, ("A", "B"))
    eng = FakeIndiaEngine()
    step = IndiaAnalysisStep(db, eng, ai_configured=True, today=lambda: SATURDAY)
    run(step, ids, market="ALL")
    noon_ist = datetime.combine(SATURDAY, dtime(12, 0), IST).astimezone(timezone.utc).replace(tzinfo=None)
    db.execute("UPDATE analyses SET analyzed_at = ?", [noon_ist])
    db.execute("UPDATE analyses SET analyzed_at = ? WHERE symbol_id = 'IN:B'", [noon_ist - timedelta(days=7)])
    eng.calls.clear()
    run(step, ids, market="ALL")  # e.g. the server restarted and caught up the weekly run again
    assert [c["deep"] for c in eng.calls] == ["if_changed", True]


def test_interrupted_runs_are_closed_on_start(tmp_path):
    from backend.storage.db import Database

    d = Database(tmp_path / "p.duckdb")
    run_id = d.start_run("refresh_all")
    d.close()
    d = Database(tmp_path / "p.duckdb")
    r = d.get_run(run_id)
    assert r["status"] == "failed" and "interrupted" in r["summary"]["error"]
