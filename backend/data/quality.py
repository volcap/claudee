"""Data-quality checks on a stored daily price series. 'fail' blocks the Phase 1 gate; 'warn' needs a look."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import numpy as np
import pandas as pd

from backend.models import QualityResult

DEFAULTS: dict[str, Any] = {
    "coverage_pass": 0.90,
    "coverage_fail": 0.80,
    "max_gap_warn_days": 7,
    "max_gap_fail_days": 14,
    "stale_warn_days": 4,
    "stale_fail_days": 7,
    "jump_warn_pct": 30,
    "history_tolerance_days": 10,
}


def weekdays_between(start: date, end: date) -> int:
    if end < start:
        return 0
    return int(np.busday_count(start, end + timedelta(days=1)))


def check_prices(bars: pd.DataFrame, today: date, history_years: int, split_dates: list[date] | None = None,
                 cfg: dict[str, Any] | None = None) -> list[QualityResult]:
    c = {**DEFAULTS, **(cfg or {})}
    if bars is None or bars.empty:
        return [QualityResult("has_data", "fail", "no price data stored")]

    df = bars.sort_values("date").reset_index(drop=True)
    dates = pd.to_datetime(df["date"]).dt.date
    first, last = dates.iloc[0], dates.iloc[-1]
    results = [QualityResult("has_data", "pass", f"{len(df)} bars, {first} to {last}")]

    # History length: short history is a warning (the stock may have listed recently), not a failure
    target_start = today - timedelta(days=round(365.25 * history_years))
    if first <= target_start + timedelta(days=c["history_tolerance_days"]):
        results.append(QualityResult("history_length", "pass", f"starts {first}"))
    else:
        results.append(QualityResult("history_length", "warn",
                                     f"starts {first}, after the {history_years}-year target {target_start} (listed later, or source gap)"))

    # Coverage of weekdays within the stored range
    expected = weekdays_between(first, last)
    coverage = len(df) / expected if expected else 1.0
    status = "pass" if coverage >= c["coverage_pass"] else ("warn" if coverage >= c["coverage_fail"] else "fail")
    results.append(QualityResult("coverage", status, f"{len(df)} of {expected} weekdays ({coverage:.0%})"))

    # Longest gap between consecutive bars
    if len(dates) > 1:
        gaps = pd.Series(pd.to_datetime(dates)).diff().dt.days.dropna()
        max_gap = int(gaps.max())
        at = dates.iloc[int(gaps.idxmax()) - 1] if max_gap else first
        status = "pass" if max_gap <= c["max_gap_warn_days"] else ("warn" if max_gap <= c["max_gap_fail_days"] else "fail")
        results.append(QualityResult("max_gap", status, f"longest gap {max_gap} days after {at}"))

    # Freshness
    age = (today - last).days
    status = "pass" if age <= c["stale_warn_days"] else ("warn" if age <= c["stale_fail_days"] else "fail")
    results.append(QualityResult("freshness", status, f"last bar {last} ({age} days old)"))

    # Impossible values
    price_cols = ["open", "high", "low", "close"]
    vals = df[price_cols].astype(float)
    problems = []
    n_missing = int(vals.isna().any(axis=1).sum())
    if n_missing:
        problems.append(f"{n_missing} rows with missing prices")
    n_nonpos = int((vals <= 0).any(axis=1).sum())
    if n_nonpos:
        problems.append(f"{n_nonpos} rows with zero or negative prices")
    eps = 1e-6
    n_hilo = int((vals["high"] + eps < vals["low"]).sum())
    if n_hilo:
        problems.append(f"{n_hilo} rows with high below low")
    out_of_range = ((vals["close"] > vals["high"] * 1.001) | (vals["close"] < vals["low"] * 0.999)).sum()
    if int(out_of_range):
        problems.append(f"{int(out_of_range)} rows with close outside high-low")
    results.append(QualityResult("valid_values", "fail" if problems else "pass", "; ".join(problems) or "all rows valid"))

    # Large one-day moves not explained by a split on record
    closes = df["close"].astype(float)
    rets = closes.pct_change().abs() * 100
    near_split = set()
    for sd in split_dates or []:
        for k in (-1, 0, 1):
            near_split.add(sd + timedelta(days=k))
    jumps = [(dates.iloc[i], rets.iloc[i]) for i in range(1, len(df))
             if rets.iloc[i] > c["jump_warn_pct"] and dates.iloc[i] not in near_split]
    if jumps:
        listed = ", ".join(f"{d} ({r:.0f}%)" for d, r in jumps[:5])
        more = f" and {len(jumps) - 5} more" if len(jumps) > 5 else ""
        results.append(QualityResult("price_jumps", "warn",
                                     f"moves above {c['jump_warn_pct']}% with no split on record: {listed}{more}"))
    else:
        results.append(QualityResult("price_jumps", "pass", "no unexplained large moves"))
    return results


def worst_status(results: list[QualityResult]) -> str:
    statuses = {r.status for r in results}
    return "fail" if "fail" in statuses else ("warn" if "warn" in statuses else "pass")
