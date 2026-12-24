"""Symbol master: one row per stock with the identifier each data source needs."""

from __future__ import annotations

from typing import Callable

from backend.models import Holding, SymbolInfo, base_symbol, symbol_id
from backend.storage.db import Database


def symbol_for_india(raw_symbol: str, exchange: str | None = "NSE", isin: str | None = None,
                     name: str | None = None) -> SymbolInfo:
    """Indian stocks are always priced from their NSE listing, whichever exchange the shares were bought on.

    Zerodha reports the exchange of purchase, and Yahoo's BSE (.BO) series are often patchy (HDFCBANK.BO and
    ONGC.BO return a few weeks). NSE is the deeper market. A BSE-only stock still works: the Yahoo source falls
    back from .NS to .BO when NSE has no data.
    """
    base, series = base_symbol("IN", raw_symbol)
    return SymbolInfo(
        symbol_id=symbol_id("IN", base), market="IN", symbol=base, currency="INR", exchange="NSE",
        series=series or "EQ", isin=isin, name=name,
        yf_ticker=f"{base}.NS", fyers_symbol=f"NSE:{base}-{series or 'EQ'}",
    )


def symbol_for_us(ticker: str, name: str | None = None) -> SymbolInfo:
    t = ticker.strip().upper()
    return SymbolInfo(
        symbol_id=symbol_id("US", t), market="US", symbol=t, currency="USD", exchange="US", name=name,
        yf_ticker=t.replace(".", "-"),  # Yahoo writes class shares as BRK-B
    )


def symbol_for_holding(h: Holding) -> SymbolInfo:
    if h.market == "IN":
        return symbol_for_india(h.symbol, h.exchange, h.isin)
    return symbol_for_us(h.symbol)


def _register(db: Database, info: SymbolInfo) -> None:
    """Upsert a symbol. If its price ticker changed (e.g. HDFCBANK.BO -> HDFCBANK.NS), drop its stored prices so
    the next refresh reloads the whole series from the new listing instead of mixing two."""
    old = db.get_symbol(info.symbol_id)
    if old is not None and old.yf_ticker and info.yf_ticker and old.yf_ticker != info.yf_ticker:
        db.delete_prices(info.symbol_id)
    db.upsert_symbol(info)


def register_holdings(db: Database, holdings: list[Holding]) -> list[str]:
    ids = []
    for h in holdings:
        info = symbol_for_holding(h)
        _register(db, info)
        ids.append(info.symbol_id)
    return ids


def register_watchlist(db: Database, stocks: list[dict[str, str]]) -> list[str]:
    ids = []
    for s in stocks:
        market = str(s.get("market", "")).upper()
        sym = str(s.get("symbol", "")).strip()
        if not sym or market not in ("IN", "US"):
            continue
        info = symbol_for_india(sym) if market == "IN" else symbol_for_us(sym)
        _register(db, info)
        ids.append(info.symbol_id)
    return ids


MetadataFetcher = Callable[[SymbolInfo], dict]


def yfinance_metadata(info: SymbolInfo) -> dict:
    """Name, sector and industry from Yahoo. Best effort: returns {} on any failure."""
    try:
        import yfinance as yf

        data = yf.Ticker(info.yf_ticker).get_info() or {}
    except Exception:
        return {}
    return {
        "name": data.get("longName") or data.get("shortName"),
        "sector": data.get("sector"),
        "industry": data.get("industry"),
    }


def enrich_metadata(db: Database, symbol_ids: list[str], fetch: MetadataFetcher = yfinance_metadata,
                    only_missing: bool = True) -> int:
    """Fill name/sector/industry where missing. Returns how many symbols gained data."""
    updated = 0
    for sid in symbol_ids:
        info = db.get_symbol(sid)
        if info is None or not info.yf_ticker:
            continue
        if only_missing and info.sector and info.name:
            continue
        meta = fetch(info)
        if not meta or not any(meta.values()):
            continue
        info.name = info.name or meta.get("name")
        info.sector = info.sector or meta.get("sector")
        info.industry = info.industry or meta.get("industry")
        db.upsert_symbol(info)
        updated += 1
    return updated
