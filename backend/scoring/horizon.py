"""Common report card: technical / fundamental / news scores (0-100, 50 = neutral) blended into one score and
view per investment horizon. Shared by both market engines."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

# Starting weights from the design spec; tuned in Phase 4 by backtesting.
HORIZON_WEIGHTS: dict[str, dict[str, float]] = {
    "short": {"technical": 0.55, "fundamental": 0.10, "news": 0.35},
    "medium": {"technical": 0.30, "fundamental": 0.45, "news": 0.25},
    "long": {"technical": 0.10, "fundamental": 0.80, "news": 0.10},
}
# A view needs data behind at least this share of the horizon's weights
MIN_COVERAGE = 0.5

HORIZON_LABELS = {"short": "2-8 weeks", "medium": "6-12 months", "long": "3+ years"}


@dataclass
class HorizonView:
    horizon: str
    score: float | None
    view: str          # Accumulate / Hold / Review / Reduce / Not enough data
    confidence: str    # High / Medium / Low
    used: list[str]    # components that had data


def view_for(score: float | None) -> str:
    if score is None:
        return "Not enough data"
    if score >= 70:
        return "Accumulate"
    if score >= 50:
        return "Hold"
    if score >= 35:
        return "Review"
    return "Reduce"


def blend(scores: dict[str, float | None], horizon: str, caps: dict[str, str] | None = None) -> HorizonView:
    """Weighted average over the components that have data; weights are renormalised over what is present.
    Components covering less than half of the horizon's weight give "Not enough data".

    Confidence: High when every component is present, Medium when one is missing, Low otherwise, or when the
    component carrying the most weight for this horizon is missing.
    """
    weights = HORIZON_WEIGHTS[horizon]
    present = {k: v for k, v in scores.items() if k in weights and v is not None}
    if not present:
        return HorizonView(horizon, None, view_for(None), "Low", [])
    total_w = sum(weights[k] for k in present)
    if total_w < MIN_COVERAGE:  # e.g. a long-term view from technicals alone would be meaningless
        return HorizonView(horizon, None, view_for(None), "Low", sorted(present))
    score = round(sum(weights[k] * present[k] for k in present) / total_w, 1)
    missing = len(weights) - len(present)
    main = max(weights, key=weights.get)
    confidence = "High" if missing == 0 else ("Medium" if missing == 1 and main in present else "Low")
    view = view_for(score)
    # Overrides (spec): a red flag caps the long-term view at Review; an engine-level block caps all at Review
    for reason, cap in (caps or {}).items():
        if cap == "all" or cap == horizon:
            if view in ("Accumulate", "Hold"):
                view = "Review"
    return HorizonView(horizon, score, view, confidence, sorted(present))


def horizon_views(scores: dict[str, float | None], caps: dict[str, str] | None = None) -> dict[str, dict[str, Any]]:
    return {h: asdict(blend(scores, h, caps)) for h in HORIZON_WEIGHTS}


def clip01(x: float) -> float:
    return max(0.0, min(100.0, x))
