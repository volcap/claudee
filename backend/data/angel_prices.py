"""Angel One SmartAPI daily candles as a price source for Indian stocks (by default the backup after Yahoo;
see prices.angel_prices in config/settings.yaml).

Candles need Angel's numeric symbol token, looked up in its public instrument list (OpenAPIScripMaster.json,
~30-40 MB, no login needed). Only NSE cash-market rows are kept, cached in data/angel/nse_tokens.json and
refreshed weekly.

Angel's price endpoint is fussy in practice: some newer API keys are refused ("Invalid API Key", AG8004) even though
login works, and it often answers "exceeding access rate" to light traffic. So for one refresh run the source turns
itself off after an AG8004 or a login problem, or after three stocks in a row are rate-limited, and the refresh
carries on without it. Candles are not adjusted for splits or bonuses; the refresh back-adjusts them the
same way it does Fyers data.
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import pandas as pd

from backend.data.prices import BAR_COLUMNS, PriceData, SourceError, empty_bars
from backend.models import SymbolInfo

log = logging.getLogger(__name__)

SCRIP_URLS = (
    "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json",
    "https://margincalculator.angelone.in/OpenAPI_File/files/OpenAPIScripMaster.json",
)
SCRIP_MAX_AGE_DAYS = 7
SERIES_ORDER = ("EQ", "BE", "BZ", "SM", "ST")
RATE_LIMIT = re.compile(r"exceeding access rate|too many requests|rate limit", re.I)
STATUS_KEY = "angel_prices_status"


def _download(url: str) -> str:
    import httpx

    r = httpx.get(url, timeout=90, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"})
    r.raise_for_status()
    return r.text


def parse_scrip_master(text: str) -> dict[str, str]:
    """{"RELIANCE-EQ": "2885", ...} for NSE cash-market rows. Scans object by object so the whole 30-40 MB list is
    never held as Python objects at once."""
    out: dict[str, str] = {}
    for m in re.finditer(r"\{[^{}]*\}", text):
        chunk = m.group(0)
        if '"NSE"' not in chunk:
            continue
        try:
            row = json.loads(chunk)
        except ValueError:
            continue
        if row.get("exch_seg") != "NSE" or (row.get("instrumenttype") or "") != "":
            continue
        sym, tok = str(row.get("symbol") or "").strip().upper(), str(row.get("token") or "").strip()
        if sym and tok.isdigit():
            out[sym] = tok
    return out


class ScripMaster:
    """Symbol -> Angel token for NSE stocks, cached on disk and refreshed weekly (stale cache used if offline)."""

    def __init__(self, data_dir: Path, download: Callable[[str], str] = _download,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self.path = Path(data_dir) / "angel" / "nse_tokens.json"
        self._download = download
        self._now = now
        self._tokens: dict[str, str] | None = None
        self.error: str | None = None

    def _load_cache(self) -> tuple[dict[str, str], datetime | None]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            return raw["tokens"], datetime.fromisoformat(raw["fetched_at"])
        except (OSError, ValueError, KeyError, TypeError):
            return {}, None

    def tokens(self) -> dict[str, str]:
        if self._tokens is not None:
            return self._tokens
        cached, fetched = self._load_cache()
        if cached and fetched and self._now() - fetched < timedelta(days=SCRIP_MAX_AGE_DAYS):
            self._tokens = cached
            return cached
        errors = []
        for url in SCRIP_URLS:
            try:
                fresh = parse_scrip_master(self._download(url))
            except Exception as e:  # noqa: BLE001 - try the next address, then fall back to the cache
                errors.append(str(e)[:120])
                continue
            if len(fresh) > 500:  # a real list has thousands of NSE stocks; anything tiny is a bad download
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".part")
                tmp.write_text(json.dumps({"fetched_at": self._now().isoformat(), "tokens": fresh}), encoding="utf-8")
                tmp.replace(self.path)
                self._tokens = fresh
                return fresh
            errors.append(f"only {len(fresh)} NSE rows")
        self.error = "Angel One instrument list could not be downloaded" + (f" ({errors[-1]})" if errors else "")
        log.warning("%s; using %s cached rows", self.error, len(cached))
        self._tokens = cached
        return cached

    def lookup(self, info: SymbolInfo) -> str | None:
        toks = self.tokens()
        base = info.symbol.upper()
        order = ([info.series.upper()] if info.series else []) + [s for s in SERIES_ORDER if s != (info.series or "").upper()]
        for series in order:
            if f"{base}-{series}" in toks:
                return toks[f"{base}-{series}"]
        return toks.get(base)


class AngelSource:
    name = "angelone"

    def __init__(self, client: Any, scrips: ScripMaster, chunk_days: int = 400, retries: int = 2,
                 pause: float = 0.6, rate_waits: tuple[float, ...] = (2.0, 5.0), sleep: Callable[[float], None] = time.sleep):
        self.client = client
        self.scrips = scrips
        self.chunk_days = chunk_days  # Angel answers at most ~500 daily candles per call
        self.retries = retries
        self.pause = max(pause, 0.4)  # stay under ~3 calls a second
        self.rate_waits = rate_waits
        self._sleep = sleep
        self.off_reason: str | None = None
        self.used = 0
        self._rate_streak = 0

    def supports(self, info: SymbolInfo) -> bool:
        return info.market == "IN" and self.off_reason is None and self.client.can_fetch()

    def _turn_off(self, reason: str) -> None:
        if self.off_reason is None:
            self.off_reason = reason
            log.warning("Angel One prices off for this run: %s", reason)

    def _get(self, token: str, start: date, end: date) -> list:
        attempt, waits = 0, list(self.rate_waits)
        while True:
            try:
                res = self.client.candles(token, f"{start.isoformat()} 09:00", f"{end.isoformat()} 15:30")
            except PermissionError as e:
                self._turn_off(str(e))
                raise SourceError(str(e)) from e
            except Exception as e:  # noqa: BLE001 - network trouble: retry, then give up on this stock
                if attempt < self.retries:
                    attempt += 1
                    self._sleep(self.pause * 2 ** attempt)
                    continue
                raise SourceError(f"Angel One unreachable: {e}") from e
            if res.get("status"):
                return res.get("data") or []
            code, msg = str(res.get("errorcode") or ""), str(res.get("message") or "")
            if code == "AG8004" or "invalid api key" in msg.lower():
                self._turn_off("Angel One refused price data for this API key (AG8004 Invalid API Key). Its newer apps "
                               "sometimes allow login and holdings but not prices; Yahoo is used instead")
                raise SourceError("AG8004 Invalid API Key")
            if code == "AB1021" or res.get("http_status") in (403, 429) or RATE_LIMIT.search(msg):
                if waits:
                    self._sleep(waits.pop(0))
                    continue
                self._rate_streak += 1
                if self._rate_streak >= 3:
                    self._turn_off("Angel One kept answering 'too many requests'; Yahoo is used for the rest of this refresh")
                raise SourceError(f"rate-limited: {msg or code}")
            if attempt < self.retries:
                attempt += 1
                self._sleep(self.pause * 2 ** attempt)
                continue
            raise SourceError(f"{code} {msg}".strip() or "no data")

    def fetch(self, info: SymbolInfo, start: date, end: date) -> PriceData:
        token = self.scrips.lookup(info)
        if not token:
            raise SourceError(self.scrips.error or f"{info.symbol} is not in Angel One's NSE instrument list")
        rows: list = []
        window_start = start
        while window_start <= end:
            window_end = min(window_start + timedelta(days=self.chunk_days - 1), end)
            rows += self._get(token, window_start, window_end)
            window_start = window_end + timedelta(days=1)
            self._sleep(self.pause)
        self._rate_streak = 0
        self.used += 1
        if not rows:
            return PriceData(bars=empty_bars(), source=self.name)
        df = pd.DataFrame([r[:6] for r in rows if isinstance(r, (list, tuple)) and len(r) >= 6],
                          columns=["ts", "open", "high", "low", "close", "volume"])
        df["date"] = [date.fromisoformat(str(t)[:10]) for t in df["ts"]]
        for col in ("open", "high", "low", "close", "volume"):
            df[col] = pd.to_numeric(df[col], errors="coerce")
        df = df.dropna(subset=["close"])
        df["adj_close"] = df["close"]  # not adjusted for dividends; splits are back-adjusted by the refresh
        df = df[BAR_COLUMNS].drop_duplicates(subset="date", keep="last").sort_values("date")
        return PriceData(bars=df.reset_index(drop=True), source=self.name)

    def summary(self) -> dict:
        """What happened this run, for the Settings page."""
        state = "off" if self.off_reason else ("ok" if self.used else "idle")
        return {"state": state, "stocks": self.used, "detail": self.off_reason or self.scrips.error,
                "at": datetime.now(timezone.utc).isoformat()}
