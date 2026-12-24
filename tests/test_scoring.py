from backend.scoring.horizon import blend, view_for
from backend.scoring.india import common_scores, key_insights
from tests.fake_engine import engine_result


def test_views_thresholds():
    assert [view_for(x) for x in (85, 70, 69.9, 50, 49, 35, 34.9, None)] == [
        "Accumulate", "Accumulate", "Hold", "Hold", "Review", "Review", "Reduce", "Not enough data"]


def test_blend_renormalises_and_sets_confidence():
    full = blend({"technical": 80, "fundamental": 60, "news": 40}, "medium")
    assert full.score == round(0.30 * 80 + 0.45 * 60 + 0.25 * 40, 1) and full.confidence == "High"
    no_news = blend({"technical": 80, "fundamental": 60, "news": None}, "long")
    assert no_news.score == round((0.1 * 80 + 0.8 * 60) / 0.9, 1) and no_news.confidence == "Medium"
    no_fund = blend({"technical": 80, "fundamental": None, "news": 50}, "long")
    assert no_fund.view == "Not enough data" and no_fund.score is None  # 20% of the long-term weight
    mid_no_fund = blend({"technical": 80, "fundamental": None, "news": 50}, "medium")
    assert mid_no_fund.score is not None and mid_no_fund.confidence == "Low"  # 55% covered, main part missing
    assert blend({"technical": None, "fundamental": None, "news": None}, "short").view == "Not enough data"


def test_caps_hold_back_good_views():
    v = blend({"technical": 90, "fundamental": 90, "news": 90}, "short", {"risk gate blocked": "all"})
    assert v.view == "Review"


def test_india_mapping():
    s = common_scores(engine_result("INFY", deep=False))
    # technical: (0.7*40 + 0.15*20*5) / 0.85 (Sentiment unavailable) -> raw 50.6 -> 75.3
    assert s["technical"] == round(50 + 0.5 * (0.7 * 40 + 0.15 * 100) / 0.85, 1)
    assert s["fundamental"] == 85.0                 # 50 + 0.5 * 70
    assert s["news"] == 42.5                        # keyword mode halved: 50 + 0.5 * (-15)
    assert set(s["views"]) == {"short", "medium", "long"}
    assert s["views"]["long"]["view"] == "Accumulate"


def test_missing_technical_means_no_technical_score():
    r = engine_result("X", deep=False)
    r["analysts"][0]["error"] = "no prices"
    assert common_scores(r)["technical"] is None


def test_key_insights_skip_boilerplate():
    ins = key_insights(engine_result("INFY", deep=False))
    assert ins and all("Max risk per trade" not in i for i in ins) and len(ins) <= 5
    assert ins[0].startswith("Fundamental:")  # strongest score first


def test_key_insights_skip_unavailable_data():
    r = engine_result("INFY", deep=False)
    r["analysts"][5]["key_points"] = ["VIX: unavailable", "Already holding INFY — check concentration risk"]
    assert not any("unavailable" in i for i in key_insights(r))
