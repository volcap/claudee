"""Screener: fields, presets, a quick score, and condition filtering over the stored snapshot."""

from __future__ import annotations

import math
from typing import Any

import pandas as pd

# key: (label, unit, group, kind). kind: num | bool | cat
FIELDS: dict[str, tuple[str, str, str, str]] = {
    "price": ("Price", "₹", "Price & trend", "num"),
    "chg_1d": ("1-day change", "%", "Price & trend", "num"),
    "ret_1w": ("1-week return", "%", "Price & trend", "num"),
    "ret_1m": ("1-month return", "%", "Price & trend", "num"),
    "ret_3m": ("3-month return", "%", "Price & trend", "num"),
    "ret_6m": ("6-month return", "%", "Price & trend", "num"),
    "ret_1y": ("1-year return", "%", "Price & trend", "num"),
    "rsi14": ("RSI (14)", "", "Price & trend", "num"),
    "above_sma50": ("Above 50-day average", "", "Price & trend", "bool"),
    "above_sma200": ("Above 200-day average", "", "Price & trend", "bool"),
    "golden_cross": ("50-day above 200-day", "", "Price & trend", "bool"),
    "pct_vs_sma200": ("Distance from 200-day average", "%", "Price & trend", "num"),
    "pct_from_52w_high": ("From 52-week high", "%", "Price & trend", "num"),
    "pct_above_52w_low": ("Above 52-week low", "%", "Price & trend", "num"),
    "volatility_1y": ("Volatility (1 year)", "%", "Price & trend", "num"),
    "avg_value_20d_cr": ("Avg daily traded value", "₹ Cr", "Price & trend", "num"),
    "market_cap_cr": ("Market cap", "₹ Cr", "Size & valuation", "num"),
    "cap_category": ("Size", "", "Size & valuation", "cat"),
    "pe": ("P/E", "x", "Size & valuation", "num"),
    "forward_pe": ("Forward P/E", "x", "Size & valuation", "num"),
    "pb": ("P/B", "x", "Size & valuation", "num"),
    "div_yield": ("Dividend yield", "%", "Size & valuation", "num"),
    "roe": ("ROE", "%", "Quality & growth", "num"),
    "roa": ("ROA", "%", "Quality & growth", "num"),
    "de": ("Debt / equity", "x", "Quality & growth", "num"),
    "current_ratio": ("Current ratio", "x", "Quality & growth", "num"),
    "profit_margin": ("Net margin", "%", "Quality & growth", "num"),
    "op_margin": ("Operating margin", "%", "Quality & growth", "num"),
    "rev_growth": ("Revenue growth (YoY qtr)", "%", "Quality & growth", "num"),
    "eps_growth": ("Earnings growth (YoY qtr)", "%", "Quality & growth", "num"),
    "beta": ("Beta", "", "Quality & growth", "num"),
    "insiders_pct": ("Held by insiders/promoters", "%", "Ownership", "num"),
    "institutions_pct": ("Held by institutions", "%", "Ownership", "num"),
    "industry": ("Industry", "", "Other", "cat"),
    "nifty500": ("In Nifty 500", "", "Other", "bool"),
    "held": ("In my holdings", "", "Other", "bool"),
    "watchlist": ("On my watchlist", "", "Other", "bool"),
    "quick_score": ("Quick score", "/100", "Other", "num"),
}
OPS = (">", ">=", "<", "<=", "=", "!=", "between", "is", "in", "contains")

PRESETS: list[dict[str, Any]] = [
    {"id": "quality_fair", "name": "Quality at a fair price",
     "description": "High return on equity, low debt, sensible valuation, still growing.",
     "conditions": [{"field": "roe", "op": ">=", "value": 15}, {"field": "de", "op": "<=", "value": 0.5},
                    {"field": "pe", "op": "<=", "value": 35}, {"field": "rev_growth", "op": ">=", "value": 8}],
     "sort": "quick_score"},
    {"id": "momentum", "name": "Momentum leaders",
     "description": "In an uptrend, strong 6-month return, near the 52-week high, not overbought.",
     "conditions": [{"field": "above_sma200", "op": "is", "value": True}, {"field": "ret_6m", "op": ">=", "value": 15},
                    {"field": "pct_from_52w_high", "op": ">=", "value": -10},
                    {"field": "rsi14", "op": "between", "value": [50, 72]}],
     "sort": "ret_6m"},
    {"id": "pullback", "name": "Pullback in an uptrend",
     "description": "Long-term uptrend, short-term dip: above the 200-day average with a cooled-off RSI.",
     "conditions": [{"field": "above_sma200", "op": "is", "value": True}, {"field": "rsi14", "op": "<=", "value": 42},
                    {"field": "ret_1y", "op": ">=", "value": 15}],
     "sort": "quick_score"},
    {"id": "value", "name": "Value with quality",
     "description": "Cheap on earnings and book, profitable, pays a dividend.",
     "conditions": [{"field": "pe", "op": "<=", "value": 15}, {"field": "pb", "op": "<=", "value": 2.5},
                    {"field": "roe", "op": ">=", "value": 12}, {"field": "div_yield", "op": ">=", "value": 1}],
     "sort": "pe", "ascending": True},
    {"id": "growth", "name": "Fast growers",
     "description": "Revenue and earnings growing 20%+ with good returns on equity.",
     "conditions": [{"field": "rev_growth", "op": ">=", "value": 20}, {"field": "eps_growth", "op": ">=", "value": 20},
                    {"field": "roe", "op": ">=", "value": 15}],
     "sort": "eps_growth"},
    {"id": "midsmall_clean", "name": "Debt-free mid & small caps",
     "description": "Mid and small caps with almost no debt and decent profitability.",
     "conditions": [{"field": "cap_category", "op": "in", "value": ["Mid", "Small"]}, {"field": "de", "op": "<=", "value": 0.1},
                    {"field": "roe", "op": ">=", "value": 12}],
     "sort": "quick_score"},
]


def fields_meta() -> list[dict[str, Any]]:
    return [{"key": k, "label": v[0], "unit": v[1], "group": v[2], "kind": v[3]} for k, v in FIELDS.items()]


def _ok(v: Any) -> bool:
    return v is not None and not (isinstance(v, float) and math.isnan(v))


def quick_score(r: dict[str, Any]) -> int | None:
    """A transparent 0-100 screen score: trend and momentum (half), quality, growth and valuation (half).

    Missing inputs are left out of both the earned and the possible points. Needs at least half of the possible
    points to have data, otherwise None. This only ranks screen results; the full analysis is the engine's.
    """
    earned = possible = 0.0

    def add(cond_value: Any, pts: list[tuple[Any, float]], maxpts: float) -> None:
        nonlocal earned, possible
        if not _ok(cond_value):
            return
        possible += maxpts
        for test, p in pts:
            if test(cond_value):
                earned += p
                return

    add(r.get("above_sma200"), [(lambda v: v is True, 12)], 12)
    add(r.get("above_sma50"), [(lambda v: v is True, 7)], 7)
    add(r.get("golden_cross"), [(lambda v: v is True, 5)], 5)
    add(r.get("ret_6m"), [(lambda v: v >= 25, 10), (lambda v: v >= 10, 7), (lambda v: v > 0, 4)], 10)
    add(r.get("rsi14"), [(lambda v: 45 <= v <= 70, 8), (lambda v: 35 <= v < 45, 5), (lambda v: 70 < v <= 78, 3)], 8)
    add(r.get("pct_from_52w_high"), [(lambda v: v >= -10, 8), (lambda v: v >= -20, 4)], 8)
    add(r.get("roe"), [(lambda v: v >= 20, 12), (lambda v: v >= 15, 9), (lambda v: v >= 10, 5)], 12)
    add(r.get("de"), [(lambda v: v <= 0.3, 10), (lambda v: v <= 1, 6), (lambda v: v <= 2, 2)], 10)
    add(r.get("rev_growth"), [(lambda v: v >= 15, 8), (lambda v: v >= 8, 5), (lambda v: v > 0, 2)], 8)
    add(r.get("eps_growth"), [(lambda v: v >= 15, 7), (lambda v: v > 0, 3)], 7)
    add(r.get("pe"), [(lambda v: 0 < v <= 20, 7), (lambda v: 0 < v <= 35, 5), (lambda v: 0 < v <= 60, 2)], 7)
    add(r.get("profit_margin"), [(lambda v: v >= 15, 6), (lambda v: v >= 8, 3)], 6)
    if possible < 50:
        return None
    return round(100 * earned / possible)


def cap_categories(market_caps: pd.Series) -> pd.Series:
    """Large/Mid/Small by market-cap rank, as SEBI/AMFI define them: top 100 large, 101-250 mid, the rest small.

    Ranked within the screener universe (Nifty 500 + watchlist), which holds nearly all of the top 500 companies,
    so ranks are close to AMFI's list.
    """
    rank = market_caps.rank(ascending=False, method="first")
    cat = pd.Series([None] * len(market_caps), index=market_caps.index, dtype=object)
    cat[rank <= 100] = "Large"
    cat[(rank > 100) & (rank <= 250)] = "Mid"
    cat[rank > 250] = "Small"
    return cat


def build_frame(universe_rows: list[dict[str, Any]], snapshot_rows: list[dict[str, Any]],
                held: set[str], watched: set[str]) -> pd.DataFrame:
    """One row per screener stock: universe info + technical metrics + fundamentals + flags + quick score."""
    snap = {r["symbol"]: r for r in snapshot_rows}
    rows = []
    for u in universe_rows:
        sym = u["symbol"]
        s = snap.get(sym) or {}
        f = s.get("fundamentals") or {}
        row = {"symbol": sym, "symbol_id": f"IN:{sym}", "name": u.get("name") or f.get("name"),
               "industry": u.get("industry") or f.get("industry_yf"), "sector": f.get("sector"),
               "nifty500": bool(u.get("nifty500")), "held": f"IN:{sym}" in held, "watchlist": f"IN:{sym}" in watched,
               **(s.get("metrics") or {}), **{k: v for k, v in f.items() if k not in ("name", "industry_yf", "sector")},
               "prices_at": s.get("prices_at"), "fundamentals_at": s.get("fundamentals_at")}
        rows.append(row)
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    if "market_cap_cr" in df:
        df["cap_category"] = cap_categories(pd.to_numeric(df["market_cap_cr"], errors="coerce"))
    else:
        df["cap_category"] = None
    df["quick_score"] = [quick_score(r) for r in df.to_dict(orient="records")]
    return df


def _test(series: pd.Series, op: str, value: Any, kind: str) -> pd.Series:
    if op == "is":
        want = value if isinstance(value, bool) else str(value).lower() in ("true", "yes", "1")
        return series.map(lambda v: v is want or v == want if _ok(v) else False).astype(bool)
    if op == "in":
        wanted = {str(x).lower() for x in (value if isinstance(value, (list, tuple)) else [value])}
        return series.map(lambda v: _ok(v) and str(v).lower() in wanted).astype(bool)
    if kind == "cat":
        s = series.map(lambda v: str(v).lower() if _ok(v) else None)
        target = str(value).lower()
        if op == "=":
            return s == target
        if op == "!=":
            return s.notna() & (s != target)
        return s.map(lambda v: v is not None and target in v).astype(bool)  # contains
    num = pd.to_numeric(series, errors="coerce")
    if op == "between":
        lo, hi = (value if isinstance(value, (list, tuple)) and len(value) == 2 else (None, None))
        return num.between(float(lo), float(hi)) if lo is not None else pd.Series(False, index=series.index)
    v = float(value)
    return {">": num > v, ">=": num >= v, "<": num < v, "<=": num <= v, "=": num == v, "!=": num != v}[op].fillna(False)


def run_screen(df: pd.DataFrame, conditions: list[dict[str, Any]], sort: str | None = "quick_score",
               ascending: bool = False, limit: int = 100) -> dict[str, Any]:
    """Apply AND-ed conditions. A stock missing data for a condition does not match (it is counted separately)."""
    if df.empty:
        return {"total": 0, "matched": 0, "missing_data": 0, "rows": []}
    mask = pd.Series(True, index=df.index)
    has_all = pd.Series(True, index=df.index)
    for c in conditions or []:
        field, op = c.get("field"), c.get("op")
        if field not in FIELDS or op not in OPS:
            raise ValueError(f"unknown field or operator: {field} {op}")
        col = df[field] if field in df else pd.Series([None] * len(df), index=df.index)
        has_all &= col.map(_ok).astype(bool)
        mask &= _test(col, op, c.get("value"), FIELDS[field][3])
    out = df[mask]
    if sort and sort in out:
        out = out.assign(_k=pd.to_numeric(out[sort], errors="coerce")).sort_values(
            "_k", ascending=ascending, na_position="last").drop(columns="_k")
    rows = out.head(limit).astype(object).where(out.head(limit).notna(), None).to_dict(orient="records")
    return {"total": int(len(df)), "matched": int(mask.sum()), "missing_data": int((~has_all).sum()), "rows": rows}
