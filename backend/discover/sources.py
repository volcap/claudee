"""Free data for the screener: Yahoo daily prices in batches, and Yahoo fundamentals per stock."""

from __future__ import annotations

import logging
import math
import time
from typing import Any, Callable

import pandas as pd

log = logging.getLogger(__name__)

BatchDownloader = Callable[[list[str]], dict[str, pd.DataFrame]]
FundamentalsFetcher = Callable[[str], dict[str, Any]]


def yahoo_batch_prices(tickers: list[str], period: str = "2y", chunk: int = 50, pause: float = 2.0) -> dict[str, pd.DataFrame]:
    """Daily bars for many tickers, a chunk per request (one request per stock would take far longer)."""
    import yfinance as yf

    out: dict[str, pd.DataFrame] = {}
    for i in range(0, len(tickers), chunk):
        part = tickers[i:i + chunk]
        for attempt in range(2):
            try:
                raw = yf.download(part, period=period, interval="1d", auto_adjust=False, actions=False,
                                  group_by="ticker", threads=True, progress=False)
                break
            except Exception as e:  # noqa: BLE001 - one retry, then skip the chunk
                log.warning("Yahoo batch download failed (%s), attempt %s", e, attempt + 1)
                raw = None
                time.sleep(pause * 5)
        if raw is not None and not raw.empty:
            for t in part:
                df = _one(raw, t, len(part))
                if df is not None:
                    out[t] = df
        if i + chunk < len(tickers):
            time.sleep(pause)
    return out


def _one(raw: pd.DataFrame, ticker: str, n: int) -> pd.DataFrame | None:
    try:
        df = raw[ticker] if isinstance(raw.columns, pd.MultiIndex) else raw
    except KeyError:
        return None
    df = df.rename(columns=lambda c: str(c).lower().replace(" ", "_")).dropna(subset=["close"])
    if df.empty:
        return None
    df = df.reset_index().rename(columns={"Date": "date", "index": "date"})
    df["date"] = pd.to_datetime(df["date"]).dt.tz_localize(None).dt.date
    cols = [c for c in ("date", "open", "high", "low", "close", "adj_close", "volume") if c in df]
    return df[cols]


def _num(v: Any, scale: float = 1.0, d: int = 2) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return round(f * scale, d)


def parse_yahoo_info(info: dict[str, Any]) -> dict[str, Any]:
    """Map Yahoo's quote summary to screener fields (₹ crore, percentages as 15.2 for 15.2%)."""
    if not info:
        return {}
    price = _num(info.get("currentPrice") or info.get("regularMarketPrice"))
    rate = _num(info.get("trailingAnnualDividendRate"), d=4)
    pe = _num(info.get("trailingPE"))
    out = {
        "market_cap_cr": _num(info.get("marketCap"), 1e-7, 0),
        "pe": pe if pe is None or pe > 0 else None,  # Yahoo leaves P/E blank for loss makers; guard anyway
        "forward_pe": _num(info.get("forwardPE")),
        "pb": _num(info.get("priceToBook")),
        "roe": _num(info.get("returnOnEquity"), 100),
        "roa": _num(info.get("returnOnAssets"), 100),
        "de": _num(info.get("debtToEquity"), 0.01, 3),  # Yahoo reports debt/equity in percent (35 = 0.35x)
        "rev_growth": _num(info.get("revenueGrowth"), 100),
        "eps_growth": _num(info.get("earningsGrowth"), 100),
        "profit_margin": _num(info.get("profitMargins"), 100),
        "op_margin": _num(info.get("operatingMargins"), 100),
        "div_yield": round(rate / price * 100, 2) if rate is not None and price else None,
        "beta": _num(info.get("beta")),
        "current_ratio": _num(info.get("currentRatio")),
        "insiders_pct": _num(info.get("heldPercentInsiders"), 100),
        "institutions_pct": _num(info.get("heldPercentInstitutions"), 100),
        "sector": info.get("sector") or None,
        "industry_yf": info.get("industry") or None,
        "name": info.get("longName") or info.get("shortName") or None,
    }
    return {k: v for k, v in out.items() if v is not None}


def yahoo_fundamentals(ticker: str) -> dict[str, Any]:
    """One stock's fundamentals from Yahoo. Raises on rate limiting so the caller can back off."""
    import yfinance as yf

    try:
        info = yf.Ticker(ticker).get_info() or {}
    except Exception as e:  # noqa: BLE001
        if "rate" in str(e).lower() or "too many" in str(e).lower():
            raise RateLimited(str(e)) from e
        return {}
    return parse_yahoo_info(info)


class RateLimited(RuntimeError):
    pass
