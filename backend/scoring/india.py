"""Map india-trade-cli's analyst reports onto the common 0-100 technical, fundamental and news scores.

Analyst score ranges (after the engine's corrections): Technical -100..+100; Fundamental -100..+100 (rescaled
from 0-100); News & Macro -100..+100 with the AI model, about +-30 in keyword mode; Sentiment about +-55;
Sector Rotation +-20; Risk Manager 0 / -20 / -50 (market-wide VIX regime).
"""

from __future__ import annotations

from typing import Any

from backend.scoring.horizon import clip01, horizon_views

UNUSABLE = {"UNKNOWN", "UNAVAILABLE"}

# Technical score: the stock's own technicals dominate; market-wide sentiment and sector tide add context
TECH_PARTS = {"Technical": (0.70, 1.0), "Sentiment": (0.15, 100 / 55), "Sector Rotation": (0.15, 5.0)}


def _usable(report: dict[str, Any] | None) -> bool:
    return bool(report) and not report.get("error") and report.get("verdict") not in UNUSABLE


def common_scores(result: dict[str, Any]) -> dict[str, Any]:
    by_name = {a["analyst"]: a for a in result.get("analysts", [])}

    technical = None
    if _usable(by_name.get("Technical")):  # without the stock's own technicals there is no technical score
        num = den = 0.0
        for name, (w, scale) in TECH_PARTS.items():
            r = by_name.get(name)
            if _usable(r):
                num += w * max(-100.0, min(100.0, float(r["score"]) * scale))
                den += w
        technical = round(clip01(50 + 0.5 * num / den), 1)

    fundamental = None
    if _usable(by_name.get("Fundamental")):
        fundamental = round(clip01(50 + 0.5 * float(by_name["Fundamental"]["score"])), 1)

    news = None
    nr = by_name.get("News & Macro")
    if _usable(nr):
        raw = float(nr["score"])
        if (nr.get("data") or {}).get("sentiment_mode") == "keyword":
            raw *= 0.5  # keyword matching is a weak signal; halve its pull until Phase 4's verified news
        news = round(clip01(50 + 0.5 * raw), 1)

    caps: dict[str, str] = {}
    gate = result.get("risk_gate") or {}
    if gate and gate.get("allowed") is False:
        caps["risk gate blocked"] = "all"
    risk = by_name.get("Risk Manager")
    if _usable(risk) and float(risk.get("score") or 0) <= -50:
        caps["market VIX above 20"] = "short"

    scores = {"technical": technical, "fundamental": fundamental, "news": news}
    return {**scores, "views": horizon_views(scores, caps), "caps": list(caps)}


def key_insights(result: dict[str, Any], limit: int = 5) -> list[str]:
    """Pick the strongest analyst points by code: highest-confidence usable analysts first, one point each,
    then a second pass. Wording is the engine's own; no numbers are changed."""
    usable = sorted((a for a in result.get("analysts", []) if _usable(a) and a.get("key_points")),
                    key=lambda a: (-abs(float(a.get("score") or 0)), -int(a.get("confidence") or 0)))
    out: list[str] = []
    for depth in range(3):
        for a in usable:
            pts = [p for p in a["key_points"] if not p.startswith(("Max risk per trade", "Checked upcoming", "Data unavailable"))
                   and "unavailable" not in p.lower() and "N/A" not in p]
            if depth < len(pts):
                out.append(f"{a['analyst']}: {pts[depth]}")
            if len(out) >= limit:
                return out
    return out
