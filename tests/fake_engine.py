"""A stand-in for the India engine service, shaped like its real output."""
from __future__ import annotations

import copy


def engine_result(symbol: str, deep: bool, tech=40.0, fund=70.0, news=-30.0, verdict="BUY", fno_plan=False):
    res = {
        "symbol": symbol, "exchange": "NSE", "ltp": 1600.0,
        "analysts": [
            {"analyst": "Technical", "verdict": "BULLISH", "confidence": 40, "score": tech, "key_points": ["RSI: 61.0 (neutral)", "EMA20 above EMA50"], "error": None, "data": {"ltp": 1600.0}},
            {"analyst": "Fundamental", "verdict": "BULLISH", "confidence": 85, "score": fund, "key_points": ["ROCE: 31.0%", "Debt/Equity: 0.05"], "error": None, "data": {"pe": 24.0}},
            {"analyst": "News & Macro", "verdict": "BEARISH", "confidence": 40, "score": news, "key_points": ["FII selling for 3 days"], "error": None, "data": {"sentiment_mode": "keyword"}},
            {"analyst": "Sentiment", "verdict": "UNAVAILABLE", "confidence": 0, "score": 0, "key_points": ["Data unavailable: no flow or breadth data loaded"], "error": None, "data": {}},
            {"analyst": "Sector Rotation", "verdict": "BULLISH", "confidence": 50, "score": 20, "key_points": ["INFY's sector (IT) is outperforming: +1.2%"], "error": None, "data": {}},
            {"analyst": "Risk Manager", "verdict": "NEUTRAL", "confidence": 70, "score": 0, "key_points": ["VIX: 13.2 — Normal range", "Max risk per trade: 2% of 500,000 = 10,000"], "error": None, "data": {"vix": 13.2}},
        ],
        "scorecard": {"verdict": verdict, "weighted_total": 18.0, "agreement": 60.0, "scores": {}, "weights": {}, "conflicts": []},
        "risk_gate": {"allowed": True, "flags": [], "warnings": [], "block_reason": ""},
        "corrections": [], "raw_scores": {}, "deep": deep, "notes": [], "seconds": 1.0,
    }
    if deep:
        plan = {"strategy_name": "Delivery Buy", "instrument_type": "EQUITY", "entry_orders": [{"instrument": symbol, "exchange": "NSE", "product": "CNC"}]}
        if fno_plan:
            plan["entry_orders"] = [{"instrument": f"{symbol} 1600 CE DEC", "exchange": "NFO"}]
        res.update({"debate": {"winner": "BULL"}, "synthesis": "VERDICT: BUY", "verdict": "BUY", "confidence": 72,
                    "strategy": "Delivery buy on dips", "trade_plans": {"neutral": plan}})
    return res


HEALTH = {"ok": True, "engine_commit": "fd03578ae0cb",
          "analysts": ["Technical", "Fundamental", "News & Macro", "Sentiment", "Sector Rotation", "Risk Manager"],
          "brokers_connected": 0, "fno_lot_sizes": 0, "options_tools": [], "broker_tools": [], "destructive_tools": [],
          "tools": ["technical_analyse", "get_holdings"]}


class FakeIndiaEngine:
    def __init__(self, verdicts=None, down=False, fno_plan=False):
        self.calls = []
        self.verdicts = verdicts or {}
        self.down = down
        self.fno_plan = fno_plan
        self.started = self.stopped = False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def status(self):
        return {"installed": True, "running": True, "ready": not self.down, "error": None, "health": copy.deepcopy(HEALTH)}

    def analyze(self, payload):
        if self.down:
            from engines.india_vibe.client import EngineUnavailable
            raise EngineUnavailable("India engine is not running")
        self.calls.append(payload)
        verdict = self.verdicts.get(payload["symbol"], "BUY")
        deep = payload["deep"] is True or (payload["deep"] == "if_changed" and payload.get("previous_verdict") != verdict)
        return engine_result(payload["symbol"], deep, verdict=verdict, fno_plan=self.fno_plan)

    def ipo_analyze(self, payload):
        self.calls.append({"ipo": payload})
        if self.down:
            from engines.india_vibe.client import EngineUnavailable
            raise EngineUnavailable("India engine is not running")
        return {"ok": True, "ai_model": "fake", "seconds": 1.0,
                "facts": {"business": "Makes widgets.", "issue": {"type": "Fresh + OFS", "fresh_cr": 500, "ofs_cr": 300,
                                                                   "objects": ["Repay debt ₹200 Cr"]},
                          "financials": [{"period": "FY2026", "revenue_cr": 1200, "pat_cr": 110}],
                          "red_flags": ["Promoters sell ₹300 Cr in the OFS"], "risks": ["Customer concentration"]},
                "bull": "Strong growth.", "bear": "Pricey.",
                "verdict": {"verdict": "APPLY FOR LISTING GAINS", "confidence": 62, "listing_view": "Positive",
                            "long_term_view": "Neutral", "summary": "Demand is strong but valuation is full.",
                            "key_positives": ["Growth"], "key_negatives": ["Valuation"], "winner": "DRAW"}}
