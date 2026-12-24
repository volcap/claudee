"""NSE stock list: every listed equity (for search) plus the Nifty 500 flag (the screener's universe).

Both lists are free CSV files published by NSE. They change slowly, so they are refreshed weekly.
"""

from __future__ import annotations

import io
import logging
from datetime import timedelta
from typing import Any, Callable

import pandas as pd

from backend.models import utcnow
from backend.storage.db import Database

log = logging.getLogger(__name__)

NIFTY500_URLS = (
    "https://archives.nseindia.com/content/indices/ind_nifty500list.csv",
    "https://www.niftyindices.com/IndexConstituent/ind_nifty500list.csv",
)
EQUITY_URLS = (
    "https://archives.nseindia.com/content/equities/EQUITY_L.csv",
    "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv",
)
# Series that trade as ordinary shares (EQ: rolling, BE/BZ: trade-for-trade, SM/ST: SME platform)
EQUITY_SERIES = {"EQ", "BE", "BZ", "SM", "ST"}
MAX_AGE = timedelta(days=7)
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0 Safari/537.36")

TextFetcher = Callable[[str], str]
YahooSearch = Callable[[str], list[dict[str, Any]]]


def http_get_text(url: str) -> str:
    import httpx

    r = httpx.get(url, headers={"User-Agent": UA, "Accept": "text/csv,*/*"}, timeout=30, follow_redirects=True)
    r.raise_for_status()
    return r.text


def _first_csv(urls: tuple[str, ...], fetch: TextFetcher) -> tuple[pd.DataFrame | None, list[str]]:
    errors = []
    for url in urls:
        try:
            df = pd.read_csv(io.StringIO(fetch(url)), dtype=str)
            df.columns = [c.strip().upper() for c in df.columns]
            if len(df):
                return df, errors
            errors.append(f"{url}: empty")
        except Exception as e:  # noqa: BLE001 - try the next mirror
            errors.append(f"{url}: {e}")
    return None, errors


def parse_lists(equity: pd.DataFrame | None, nifty500: pd.DataFrame | None) -> list[dict[str, Any]]:
    """Merge NSE's equity list and the Nifty 500 list into one row per symbol."""
    rows: dict[str, dict[str, Any]] = {}
    if equity is not None:
        for r in equity.fillna("").to_dict(orient="records"):
            sym = str(r.get("SYMBOL", "")).strip().upper()
            series = str(r.get("SERIES", "")).strip().upper()
            if not sym or (series and series not in EQUITY_SERIES):
                continue
            rows[sym] = {"symbol": sym, "name": str(r.get("NAME OF COMPANY", "")).strip() or None,
                         "isin": str(r.get("ISIN NUMBER", "")).strip() or None, "series": series or None,
                         "industry": None, "nifty500": False}
    if nifty500 is not None:
        for r in nifty500.fillna("").to_dict(orient="records"):
            sym = str(r.get("SYMBOL", "")).strip().upper()
            if not sym:
                continue
            row = rows.setdefault(sym, {"symbol": sym, "name": None, "isin": None, "series": None})
            row["name"] = row.get("name") or str(r.get("COMPANY NAME", "")).strip() or None
            row["isin"] = row.get("isin") or str(r.get("ISIN CODE", "")).strip() or None
            row["series"] = row.get("series") or str(r.get("SERIES", "")).strip() or None
            row["industry"] = str(r.get("INDUSTRY", "")).strip() or None
            row["nifty500"] = True
    return sorted(rows.values(), key=lambda x: x["symbol"])


def refresh_universe(db: Database, fetch: TextFetcher = http_get_text, force: bool = False) -> dict[str, Any]:
    """Reload the stock list if it is older than a week (or forced). Keeps the old list if NSE is unreachable."""
    counts = db.universe_counts()
    if not force and counts["stocks"] and counts["updated_at"] and utcnow() - counts["updated_at"] < MAX_AGE:
        return {**counts, "refreshed": False, "errors": []}
    equity, e1 = _first_csv(EQUITY_URLS, fetch)
    n500, e2 = _first_csv(NIFTY500_URLS, fetch)
    errors = e1 + e2
    if n500 is None and counts["nifty500"]:
        # Without the Nifty 500 file the screener would lose its universe: keep the stored list
        log.warning("Nifty 500 list unavailable, keeping the stored stock list: %s", errors)
        return {**counts, "refreshed": False, "errors": errors}
    rows = parse_lists(equity, n500)
    if not rows:
        return {**counts, "refreshed": False, "errors": errors or ["NSE lists were empty"]}
    db.replace_universe(rows)
    return {**db.universe_counts(), "refreshed": True, "errors": errors}


def yahoo_search(query: str) -> list[dict[str, Any]]:
    """Fallback search on Yahoo for Indian listings (NSE .NS, BSE .BO). Best effort."""
    try:
        import yfinance as yf

        quotes = yf.Search(query, max_results=10, news_count=0).quotes or []
    except Exception:  # noqa: BLE001
        return []
    out, seen = [], set()
    for q in quotes:
        t = str(q.get("symbol", ""))
        if not t.endswith((".NS", ".BO")):
            continue
        base = t.rsplit(".", 1)[0].upper()
        if base in seen:
            continue
        seen.add(base)
        out.append({"symbol": base, "name": q.get("longname") or q.get("shortname"), "industry": q.get("industry"),
                    "nifty500": False, "source": "yahoo", "bse_only": t.endswith(".BO")})
    return out


def search(db: Database, query: str, limit: int = 12, fallback: YahooSearch | None = yahoo_search) -> list[dict[str, Any]]:
    """Stocks whose symbol or name matches. Exact symbol first, then symbol prefix, then name matches."""
    q = " ".join(query.strip().upper().split())
    if not q:
        return []
    rows = db.fetch_dicts(
        """
        SELECT symbol, name, industry, nifty500,
               CASE WHEN symbol = ? THEN 0 WHEN symbol LIKE ? THEN 1 WHEN upper(name) LIKE ? THEN 2 ELSE 3 END AS rank
        FROM universe
        WHERE symbol LIKE ? OR upper(name) LIKE ? OR replace(upper(name), ' ', '') LIKE ?
        ORDER BY rank, nifty500 DESC, symbol LIMIT ?
        """,
        [q, q + "%", q + "%", "%" + q + "%", "%" + q + "%", "%" + q.replace(" ", "") + "%", limit],
    )
    for r in rows:
        r.pop("rank", None)
        r["source"] = "nse"
    if not rows and fallback is not None:
        rows = fallback(query)[:limit]
    return rows
