"""Discover: keeps the stock list and screener data fresh, runs screens, and searches stocks."""

from __future__ import annotations

import logging
import threading
import time
from datetime import timedelta
from typing import Any, Callable

from backend.config import Settings
from backend.discover import screener, universe
from backend.discover.metrics import compute_metrics
from backend.discover.sources import (BatchDownloader, FundamentalsFetcher, RateLimited, yahoo_batch_prices,
                                      yahoo_fundamentals)
from backend.models import utcnow
from backend.storage.db import Database

log = logging.getLogger(__name__)
FUNDAMENTALS_MAX_AGE = timedelta(days=7)


class DiscoverBusy(RuntimeError):
    pass


class DiscoverService:
    def __init__(self, db: Database, settings: Settings,
                 fetch_text: universe.TextFetcher = universe.http_get_text,
                 download_prices: BatchDownloader = yahoo_batch_prices,
                 fetch_fundamentals: FundamentalsFetcher = yahoo_fundamentals,
                 yahoo_search: universe.YahooSearch | None = universe.yahoo_search,
                 fundamentals_pause: float = 0.4, sleep: Callable[[float], None] = time.sleep):
        self.db = db
        self.settings = settings
        self.fetch_text = fetch_text
        self.download_prices = download_prices
        self.fetch_fundamentals = fetch_fundamentals
        self.yahoo_search = yahoo_search
        self.fundamentals_pause = fundamentals_pause
        self.sleep = sleep
        self._lock = threading.Lock()
        self.progress: dict[str, Any] = {"state": "idle"}

    @property
    def busy(self) -> bool:
        return self._lock.locked()

    # ── stocks in scope ──────────────────────────────────────
    def watched_ids(self) -> set[str]:
        yaml_ids = {f"IN:{str(s.get('symbol', '')).strip().upper()}" for s in self.settings.watchlist()
                    if str(s.get("market", "")).upper() == "IN" and s.get("symbol")}
        return set(self.db.watchlist_ids()) | yaml_ids

    def held_ids(self) -> set[str]:
        return {p["symbol_id"] for p in self.db.current_positions() if p.get("market") == "IN"}

    def universe_rows(self) -> list[dict[str, Any]]:
        """Nifty 500 + watchlist + Indian holdings (holdings are included so they can be compared)."""
        extra = sorted(s.split(":", 1)[1] for s in self.watched_ids() | self.held_ids())
        rows = self.db.fetch_dicts("SELECT * FROM universe WHERE nifty500 ORDER BY symbol")
        have = {r["symbol"] for r in rows}
        for sym in extra:
            if sym in have:
                continue
            row = self.db.universe_row(sym) or {"symbol": sym, "name": None, "industry": None, "nifty500": False}
            info = self.db.get_symbol(f"IN:{sym}")
            if info is not None:
                row = {**row, "name": row.get("name") or info.name, "industry": row.get("industry") or info.industry}
            rows.append(row)
        return rows

    # ── status ───────────────────────────────────────────────
    def status(self) -> dict[str, Any]:
        rows = self.db.screener_rows()
        prices_at = max((r["prices_at"] for r in rows if r["prices_at"]), default=None)
        fund_at = max((r["fundamentals_at"] for r in rows if r["fundamentals_at"]), default=None)
        return {
            "universe": self.db.universe_counts(), "in_scope": len(self.universe_rows()),
            "with_prices": sum(1 for r in rows if r["metrics"]), "with_fundamentals": sum(1 for r in rows if r["fundamentals"]),
            "prices_at": prices_at, "fundamentals_at": fund_at, "running": self.busy, "progress": self.progress,
            "last_job": self.db.get_meta("screener_last_job"),
        }

    # ── jobs ─────────────────────────────────────────────────
    def start(self, kind: str = "all", force: bool = False) -> None:
        """Start a background update. kind: 'prices' (fast, daily) or 'all' (also fundamentals, weekly)."""
        if kind not in ("prices", "all"):
            raise ValueError("kind must be 'prices' or 'all'")
        if not self._lock.acquire(blocking=False):
            raise DiscoverBusy("a screener update is already running")
        threading.Thread(target=self._run_locked, args=(kind, force), daemon=True).start()

    def run(self, kind: str = "all", force: bool = False) -> dict[str, Any]:
        """Run an update in this thread (the scheduler and tests use this)."""
        if not self._lock.acquire(blocking=False):
            raise DiscoverBusy("a screener update is already running")
        return self._run_locked(kind, force)

    def _run_locked(self, kind: str, force: bool) -> dict[str, Any]:
        started = utcnow()
        result: dict[str, Any] = {"kind": kind, "started_at": started, "notes": []}
        try:
            self.progress = {"state": "running", "step": "stock list"}
            u = universe.refresh_universe(self.db, self.fetch_text, force=force)
            result["universe"] = {k: u[k] for k in ("stocks", "nifty500", "refreshed")}
            if u["errors"]:
                result["notes"].append("NSE stock list: " + "; ".join(u["errors"][:2]))
            rows = self.universe_rows()
            if not rows:
                result["notes"].append("No stocks in scope: the NSE stock list could not be loaded")
            else:
                result["prices"] = self._update_prices([r["symbol"] for r in rows])
                if kind == "all":
                    result["fundamentals"] = self._update_fundamentals([r["symbol"] for r in rows], force)
            result["status"] = "ok" if not result["notes"] else "partial"
        except Exception as e:  # noqa: BLE001 - record and keep the server running
            log.exception("screener update failed")
            result["status"], result["error"] = "failed", str(e)
        finally:
            result["finished_at"] = utcnow()
            self.db.set_meta("screener_last_job", result)
            self.progress = {"state": "idle"}
            self._lock.release()
        return result

    def _update_prices(self, symbols: list[str]) -> dict[str, Any]:
        self.progress = {"state": "running", "step": "prices", "done": 0, "total": len(symbols)}
        tickers = {f"{s}.NS": s for s in symbols}
        data = self.download_prices(list(tickers))
        missing = [s for t, s in tickers.items() if t not in data]
        if missing:  # BSE-only or newly listed: try the BSE listing
            more = self.download_prices([f"{s}.BO" for s in missing])
            data.update(more)
            tickers.update({f"{s}.BO": s for s in missing})
        ok = 0
        for t, bars in data.items():
            m = compute_metrics(bars)
            if m:
                self.db.save_screener_metrics(tickers[t], {**m, "ticker": t})
                ok += 1
        self.progress = {"state": "running", "step": "prices", "done": ok, "total": len(symbols)}
        return {"loaded": ok, "of": len(symbols)}

    def _update_fundamentals(self, symbols: list[str], force: bool) -> dict[str, Any]:
        age = self.db.fundamentals_age()
        now = utcnow()
        todo = [s for s in symbols if force or s not in age or now - age[s] > FUNDAMENTALS_MAX_AGE]
        tickers = {r["symbol"]: (r["metrics"] or {}).get("ticker") for r in self.db.screener_rows()}
        ok = failed = 0
        waited = False
        for i, sym in enumerate(todo):
            self.progress = {"state": "running", "step": "fundamentals", "done": i, "total": len(todo)}
            ticker = tickers.get(sym) or f"{sym}.NS"
            try:
                f = self.fetch_fundamentals(ticker)
            except RateLimited:
                if waited:  # rate-limited twice: stop here, the rest is picked up next time
                    break
                waited = True
                self.sleep(60)
                try:
                    f = self.fetch_fundamentals(ticker)
                except RateLimited:
                    break
            if f:
                self.db.save_screener_fundamentals(sym, f)
                ok += 1
            else:
                failed += 1
            self.sleep(self.fundamentals_pause)
        return {"loaded": ok, "failed": failed, "due": len(todo), "fresh": len(symbols) - len(todo)}

    # ── queries ──────────────────────────────────────────────
    def frame(self):
        return screener.build_frame(self.universe_rows(), self.db.screener_rows(), self.held_ids(), self.watched_ids())

    def screen(self, conditions: list[dict[str, Any]], sort: str | None = "quick_score", ascending: bool = False,
               limit: int = 100) -> dict[str, Any]:
        return screener.run_screen(self.frame(), conditions, sort, ascending, limit)

    def search(self, query: str, limit: int = 12) -> list[dict[str, Any]]:
        if not self.db.universe_counts()["stocks"]:
            try:
                universe.refresh_universe(self.db, self.fetch_text)
            except Exception:  # noqa: BLE001 - fall back to Yahoo below
                log.exception("stock list refresh failed during search")
        rows = universe.search(self.db, query, limit, self.yahoo_search)
        held, watched = self.held_ids(), self.watched_ids()
        for r in rows:
            sid = f"IN:{r['symbol']}"
            r.update({"symbol_id": sid, "held": sid in held, "watchlist": sid in watched})
        return rows

    def stock_row(self, symbol: str) -> dict[str, Any] | None:
        df = self.frame()
        if df.empty:
            return None
        hit = df[df["symbol"] == symbol.upper()]
        if hit.empty:
            return None
        return hit.astype(object).where(hit.notna(), None).to_dict(orient="records")[0]
