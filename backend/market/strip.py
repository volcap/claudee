"""The one-line market strip: Indian indices, India VIX, USD/INR, and gold / silver / crude in rupees.

Sources (free):
- NSE indices and India VIX: NSE's allIndices feed (one call returns every NSE index), falling back to Yahoo.
- Sensex, USD/INR and commodities: Yahoo daily bars (one batch call); today's bar moves during the session.

Gold, silver and crude are international prices (COMEX gold and silver, ICE Brent, NYMEX WTI) converted at the
current USD/INR rate. They leave out import duty and GST, so Indian MCX prices are higher, by roughly the duty.
The change shown for them is in rupees, so it includes the rupee's own move.

The list is configurable in config/settings.yaml under market_strip.items.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from datetime import date, datetime, time as dtime, timezone
from typing import Any, Callable

import pandas as pd

from backend.models import IST

log = logging.getLogger(__name__)

TROY_OUNCE_G = 31.1034768
CONVERSIONS = {  # rupee unit -> multiplier on (USD price x USD/INR)
    "gold_10g": (10 / TROY_OUNCE_G, "₹ per 10 g", "$ per troy ounce"),
    "silver_kg": (1000 / TROY_OUNCE_G, "₹ per kg", "$ per troy ounce"),
    "barrel": (1.0, "₹ per barrel", "$ per barrel"),
}
FX_TICKER = "INR=X"

DEFAULT_ITEMS: list[dict[str, Any]] = [
    {"id": "nifty50", "label": "Nifty 50", "nse": "NIFTY 50", "yahoo": "^NSEI"},
    {"id": "nifty100", "label": "Nifty 100", "nse": "NIFTY 100", "yahoo": "^CNX100"},
    {"id": "banknifty", "label": "Bank Nifty", "nse": "NIFTY BANK", "yahoo": "^NSEBANK"},
    {"id": "sensex", "label": "Sensex", "yahoo": "^BSESN"},
    {"id": "midcap", "label": "Midcap 100", "nse": "NIFTY MIDCAP 100"},
    {"id": "vix", "label": "India VIX", "nse": "INDIA VIX", "yahoo": "^INDIAVIX", "decimals": 2,
     "note": "Expected Nifty volatility over the next 30 days (%); higher means more fear"},
    {"id": "usdinr", "label": "USD/INR", "yahoo": FX_TICKER, "decimals": 2, "prefix": "₹"},
    {"id": "gold", "label": "Gold", "yahoo": "GC=F", "convert": "gold_10g", "prefix": "₹", "decimals": 0},
    {"id": "silver", "label": "Silver", "yahoo": "SI=F", "convert": "silver_kg", "prefix": "₹", "decimals": 0},
    {"id": "brent", "label": "Brent", "yahoo": "BZ=F", "convert": "barrel", "prefix": "₹", "decimals": 0},
    {"id": "crude", "label": "Crude WTI", "yahoo": "CL=F", "convert": "barrel", "prefix": "₹", "decimals": 0},
]
SOURCE_NAMES = {"GC=F": "COMEX gold futures", "SI=F": "COMEX silver futures", "BZ=F": "ICE Brent futures",
                "CL=F": "NYMEX WTI crude futures"}

OPEN, CLOSE = dtime(9, 15), dtime(15, 30)
CLOSED_REFRESH_SECONDS = 300

NseFetch = Callable[[], Any]
YahooFetch = Callable[[list[str]], dict[str, pd.DataFrame]]


def _f(v: Any) -> float | None:
    try:
        x = float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return None if math.isnan(x) or math.isinf(x) else x


def parse_nse_indices(raw: Any) -> tuple[dict[str, dict[str, Any]], str | None]:
    """{"NIFTY 50": {"last", "prev", "as_of"}} from NSE's allIndices answer, plus its timestamp."""
    rows = raw.get("data") if isinstance(raw, dict) else None
    stamp = raw.get("timestamp") if isinstance(raw, dict) else None
    out: dict[str, dict[str, Any]] = {}
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        name = str(r.get("index") or r.get("indexSymbol") or "").strip().upper()
        last = _f(r.get("last") if r.get("last") is not None else r.get("lastPrice"))
        if not name or last is None:
            continue
        prev = _f(r.get("previousClose"))
        if prev is None:
            change = _f(r.get("variation"))
            prev = last - change if change is not None else None
        out[name] = {"last": last, "prev": prev, "as_of": stamp}
    return out, stamp


def parse_nse_stamp(stamp: Any) -> datetime | None:
    for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M"):
        try:
            return datetime.strptime(str(stamp).strip(), fmt).replace(tzinfo=IST)
        except ValueError:
            continue
    return None


def market_status(nse_stamp: Any, now: datetime) -> dict[str, Any]:
    """NSE is "Live" on weekdays 09:15-15:30 IST, unless NSE's own timestamp says it hasn't traded today (a holiday)."""
    now = now.astimezone(IST)
    in_hours = now.weekday() < 5 and OPEN <= now.time() < CLOSE
    stamp = parse_nse_stamp(nse_stamp) if nse_stamp else None
    is_open = in_hours and (stamp is None or stamp.date() == now.date())
    return {"open": is_open, "label": "Live" if is_open else "Closed", "nse_time": nse_stamp}


def last_two(df: pd.DataFrame | None) -> tuple[float | None, float | None, date | None]:
    """Latest close, the close before it, and the latest bar's date."""
    if df is None or df.empty or "close" not in df:
        return None, None, None
    d = df.dropna(subset=["close"])
    if d.empty:
        return None, None, None
    last = _f(d["close"].iloc[-1])
    prev = _f(d["close"].iloc[-2]) if len(d) > 1 else None
    return last, prev, d["date"].iloc[-1] if "date" in d else None


def _default_nse() -> Any:
    from backend.ipo.nse import NseSession

    s = NseSession(timeout=8)
    try:
        return s.get_json("/api/allIndices")
    finally:
        s.close()


def _default_yahoo(tickers: list[str]) -> dict[str, pd.DataFrame]:
    from backend.discover.sources import yahoo_batch_prices

    return yahoo_batch_prices(tickers, period="5d", chunk=50, pause=0)


class MarketStrip:
    def __init__(self, items: list[dict[str, Any]] | None = None, ttl_seconds: float = 120,
                 nse_fetch: NseFetch = _default_nse, yahoo_fetch: YahooFetch = _default_yahoo,
                 clock: Callable[[], float] = time.monotonic, now: Callable[[], datetime] = lambda: datetime.now(IST)):
        self.items = items or DEFAULT_ITEMS
        self.ttl = ttl_seconds
        self._nse = nse_fetch
        self._yahoo = yahoo_fetch
        self._clock = clock
        self._now = now
        self._lock = threading.Lock()
        self._cache: dict[str, Any] | None = None
        self._at = -math.inf

    @classmethod
    def from_config(cls, cfg: dict[str, Any] | None, **kw) -> "MarketStrip":
        cfg = cfg or {}
        items = [i for i in (cfg.get("items") or []) if isinstance(i, dict) and i.get("label")] or None
        return cls(items=items, ttl_seconds=float(cfg.get("refresh_seconds", 120)), **kw)

    def refresh_for(self, data: dict[str, Any] | None) -> float:
        """Seconds between updates: the configured interval while NSE is open, at least 5 minutes when it's closed."""
        is_open = bool(((data or {}).get("market") or {}).get("open"))
        return self.ttl if is_open else max(self.ttl, CLOSED_REFRESH_SECONDS)

    def _stale(self) -> bool:
        return self._cache is None or self._clock() - self._at >= self.refresh_for(self._cache)

    def get(self) -> dict[str, Any]:
        """Cached quotes; refreshed when older than the interval. A request that arrives mid-refresh gets the last copy."""
        if not self._stale():
            return self._cache
        if not self._lock.acquire(blocking=self._cache is None):
            return self._cache or {"items": [], "updated_at": None, "errors": ["Loading"]}
        try:
            if self._stale():
                self._cache = self._build()
                self._at = self._clock()
            return self._cache
        finally:
            self._lock.release()

    def _build(self) -> dict[str, Any]:
        errors: list[str] = []
        nse: dict[str, dict[str, Any]] = {}
        stamp = None
        if any(i.get("nse") for i in self.items):
            try:
                nse, stamp = parse_nse_indices(self._nse())
            except Exception as e:  # noqa: BLE001 - fall back to Yahoo for those indices
                errors.append(f"NSE indices unavailable ({str(e)[:80]}); using Yahoo")
                log.info("NSE allIndices failed: %s", e)
        need = {FX_TICKER} if any(i.get("convert") for i in self.items) else set()
        for i in self.items:
            if i.get("yahoo") and not (i.get("nse") and str(i["nse"]).upper() in nse):
                need.add(i["yahoo"])
        yahoo: dict[str, pd.DataFrame] = {}
        if need:
            try:
                yahoo = self._yahoo(sorted(need)) or {}
            except Exception as e:  # noqa: BLE001
                errors.append(f"Yahoo prices unavailable ({str(e)[:80]})")
                log.info("Yahoo strip download failed: %s", e)
        fx_last, fx_prev, _ = last_two(yahoo.get(FX_TICKER))
        out = [self._quote(i, nse, yahoo, fx_last, fx_prev) for i in self.items]
        return {"items": out, "updated_at": datetime.now(timezone.utc).isoformat(), "errors": errors,
                "market": market_status(stamp, self._now())}

    def _quote(self, item: dict[str, Any], nse: dict, yahoo: dict, fx_last: float | None, fx_prev: float | None) -> dict[str, Any]:
        q: dict[str, Any] = {"id": item.get("id") or item["label"].lower().replace(" ", "_"), "label": item["label"],
                             "decimals": int(item.get("decimals", 2)), "prefix": item.get("prefix", ""),
                             "value": None, "prev": None, "change": None, "change_pct": None, "as_of": None,
                             "source": None, "note": item.get("note")}
        key = str(item.get("nse") or "").upper()
        if key and key in nse:
            n = nse[key]
            q.update(value=n["last"], prev=n["prev"], as_of=n["as_of"], source="NSE")
        elif item.get("yahoo"):
            last, prev, day = last_two(yahoo.get(item["yahoo"]))
            q.update(value=last, prev=prev, as_of=str(day) if day else None, source="Yahoo Finance")
            conv = CONVERSIONS.get(item.get("convert") or "")
            if conv and last is not None:
                mult, inr_unit, usd_unit = conv
                src = SOURCE_NAMES.get(item["yahoo"], item["yahoo"])
                if fx_last:
                    q["usd"] = last
                    q["value"] = last * fx_last * mult
                    q["prev"] = prev * (fx_prev or fx_last) * mult if prev is not None else None
                    q["unit"] = inr_unit
                    q["note"] = (f"{src}: ${last:,.2f} {usd_unit.removeprefix('$ ')} × ₹{fx_last:,.2f}. International "
                                 "price; excludes import duty and GST, so MCX prices are higher")
                else:  # no exchange rate: show dollars rather than nothing
                    q["prefix"], q["unit"] = "$", usd_unit
                    q["note"] = f"{src}; rupee rate unavailable, shown in dollars"
        if q["value"] is not None and q["prev"]:
            q["change"] = q["value"] - q["prev"]
            q["change_pct"] = q["change"] / q["prev"] * 100
        return q
