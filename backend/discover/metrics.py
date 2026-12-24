"""Technical screener metrics from daily prices (pure functions, no I/O)."""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

TRADING_DAYS = {"ret_1w": 5, "ret_1m": 21, "ret_3m": 63, "ret_6m": 126, "ret_1y": 252}


def _r(x: Any, d: int = 2) -> float | None:
    if x is None:
        return None
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) or math.isinf(f) else round(f, d)


def rsi(close: pd.Series, period: int = 14) -> float | None:
    """Wilder's RSI of the last bar."""
    if len(close) <= period:
        return None
    delta = close.diff().dropna()
    gain = delta.clip(lower=0).ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    g, l = gain.iloc[-1], loss.iloc[-1]
    if pd.isna(g) or pd.isna(l):
        return None
    if l == 0:
        return 100.0 if g > 0 else 50.0
    return 100 - 100 / (1 + g / l)


def compute_metrics(bars: pd.DataFrame) -> dict[str, Any]:
    """bars: date, open, high, low, close, adj_close (optional), volume, oldest first.

    Returns price, returns over 1w-1y, RSI, 50/200-day averages, 52-week range, volatility and traded value.
    A metric needing more history than is available is None.
    """
    if bars is None or bars.empty or "close" not in bars:
        return {}
    df = bars.dropna(subset=["close"]).sort_values("date")
    df = df[df["close"] > 0]
    if df.empty:
        return {}
    close = df["close"].astype(float).reset_index(drop=True)
    adj = (df["adj_close"] if "adj_close" in df and df["adj_close"].notna().all() else df["close"]).astype(float)
    adj = adj.reset_index(drop=True)
    n = len(close)
    last = close.iloc[-1]
    out: dict[str, Any] = {"price": _r(last), "bars": n, "last_date": str(pd.to_datetime(df["date"].iloc[-1]).date())}
    out["chg_1d"] = _r((adj.iloc[-1] / adj.iloc[-2] - 1) * 100) if n >= 2 else None
    for key, k in TRADING_DAYS.items():
        out[key] = _r((adj.iloc[-1] / adj.iloc[-1 - k] - 1) * 100) if n > k else None

    out["rsi14"] = _r(rsi(close))
    sma50 = close.rolling(50).mean().iloc[-1] if n >= 50 else None
    sma200 = close.rolling(200).mean().iloc[-1] if n >= 200 else None
    out["sma50"], out["sma200"] = _r(sma50), _r(sma200)
    out["above_sma50"] = bool(last > sma50) if sma50 is not None else None
    out["above_sma200"] = bool(last > sma200) if sma200 is not None else None
    out["golden_cross"] = bool(sma50 > sma200) if sma50 is not None and sma200 is not None else None
    out["pct_vs_sma200"] = _r((last / sma200 - 1) * 100) if sma200 else None

    year = df.tail(252)
    hi = (year["high"] if "high" in year and year["high"].notna().any() else year["close"]).astype(float).max()
    lo = (year["low"] if "low" in year and year["low"].notna().any() else year["close"]).astype(float).min()
    if n >= 200:  # a 52-week range needs most of a year
        out["high_52w"], out["low_52w"] = _r(hi), _r(lo)
        out["pct_from_52w_high"] = _r((last / hi - 1) * 100) if hi else None
        out["pct_above_52w_low"] = _r((last / lo - 1) * 100) if lo else None
    else:
        out["high_52w"] = out["low_52w"] = out["pct_from_52w_high"] = out["pct_above_52w_low"] = None

    logret = np.log(adj / adj.shift(1)).dropna().tail(252)
    out["volatility_1y"] = _r(logret.std() * math.sqrt(252) * 100) if len(logret) >= 120 else None
    if "volume" in df and df["volume"].notna().any():
        value = (df["close"].astype(float) * df["volume"].astype(float)).tail(20)
        out["avg_value_20d_cr"] = _r(value.mean() / 1e7)  # ₹ crore per day
    else:
        out["avg_value_20d_cr"] = None
    return out
