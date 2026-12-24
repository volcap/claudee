"""Plain data types shared across the backend."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


def utcnow() -> datetime:
    """Naive UTC timestamp, the form stored in TIMESTAMP columns."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def ist_now() -> datetime:
    return datetime.now(IST)


def symbol_id(market: str, symbol: str) -> str:
    return f"{market.upper()}:{symbol.upper()}"


@dataclass(frozen=True)
class Holding:
    """One position as reported by a broker export or CSV."""

    market: str            # 'IN' or 'US'
    symbol: str            # NSE/BSE trading symbol or US ticker, as reported
    quantity: float
    avg_cost: float | None
    currency: str
    source: str            # 'zerodha', 'angelone' or 'us_csv'
    exchange: str | None = None
    isin: str | None = None
    last_price: float | None = None

    @property
    def symbol_id(self) -> str:
        return symbol_id(self.market, base_symbol(self.market, self.symbol)[0])


@dataclass
class SymbolInfo:
    symbol_id: str
    market: str
    symbol: str
    currency: str
    exchange: str | None = None
    series: str | None = None
    isin: str | None = None
    name: str | None = None
    yf_ticker: str | None = None
    fyers_symbol: str | None = None
    sector: str | None = None
    industry: str | None = None


@dataclass
class QualityResult:
    check: str
    status: str            # 'pass', 'warn', 'fail'
    detail: str = ""


@dataclass
class RefreshSummary:
    kind: str
    holdings_source_notes: list[str] = field(default_factory=list)
    symbols: int = 0
    loaded: int = 0
    failed: list[str] = field(default_factory=list)
    sources: dict[str, str] = field(default_factory=dict)   # symbol_id -> source used
    quality_fails: list[str] = field(default_factory=list)
    quality_warns: list[str] = field(default_factory=list)
    analysed: int = 0
    deep_analysed: int = 0
    analysis_failed: list[str] = field(default_factory=list)
    analysis_notes: list[str] = field(default_factory=list)
    ai: bool = True          # AI debates allowed in this run (a quick manual refresh turns them off)

    @property
    def status(self) -> str:
        if self.symbols and self.loaded == 0:
            return "failed"
        if self.failed or self.quality_fails or self.analysis_failed:
            return "partial"
        return "ok"


# Zerodha / NSE series suffixes that are not part of the company symbol
_NSE_SERIES = {"BE", "BZ", "SM", "ST", "BL", "IL", "GB", "N1", "N2", "N3", "N4", "N5", "N6", "N7", "N8", "N9"}


def base_symbol(market: str, raw: str) -> tuple[str, str | None]:
    """Split an exchange symbol into (company symbol, series).

    'INFY' -> ('INFY', None); 'XYZ-BE' -> ('XYZ', 'BE'); US 'brk.b' -> ('BRK.B', None).
    """
    s = raw.strip().upper()
    if market == "IN" and "-" in s:
        head, _, tail = s.rpartition("-")
        if tail in _NSE_SERIES and head:
            return head, tail
    return s, None


def token_expiry(created_at: datetime, provider: str | None = None) -> datetime:
    """Kite and Fyers access tokens lapse at about 06:00 IST the next morning. Angel One logs every API session out
    at midnight IST."""
    created_ist = created_at.astimezone(IST)
    if provider == "angelone":
        next_day = (created_ist + timedelta(days=1)).date()
        return datetime(next_day.year, next_day.month, next_day.day, 0, 0, tzinfo=IST)
    next_day = (created_ist + timedelta(days=1)).date()
    expiry = datetime(next_day.year, next_day.month, next_day.day, 6, 0, tzinfo=IST)
    if created_ist.hour < 6:  # logged in after midnight but before 06:00
        expiry = datetime(created_ist.year, created_ist.month, created_ist.day, 6, 0, tzinfo=IST)
    return expiry
