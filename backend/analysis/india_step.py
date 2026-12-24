"""Run the India engine for every Indian stock after a price refresh, and store the results."""

from __future__ import annotations

import logging
import threading
from datetime import date, timedelta
from typing import Any, Callable, Protocol

from backend.models import RefreshSummary, ist_now
from backend.scoring.india import common_scores, key_insights
from backend.storage.db import Database

log = logging.getLogger(__name__)
ENGINE = "india-trade-cli"


def _ist_date(ts: Any) -> date | None:
    """analyzed_at is naive UTC; the schedule runs on IST dates."""
    if ts is None:
        return None
    from datetime import datetime, timezone

    from backend.models import IST

    t = ts if isinstance(ts, datetime) else datetime.fromisoformat(str(ts))
    return t.replace(tzinfo=timezone.utc).astimezone(IST).date()


class Engine(Protocol):
    def analyze(self, payload: dict[str, Any]) -> dict[str, Any]: ...

    def status(self) -> dict[str, Any]: ...


class EngineDown(RuntimeError):
    pass


DEFAULTS = {
    "enabled": True,
    "deep": {
        "weekly_full_run": True,        # Saturday's full run: AI debate for every stock (within max_per_run)
        "first_time": True,             # a stock that never had an AI debate gets one
        "on_verdict_change": True,      # daily: re-run the AI only if the rule-based verdict changed
        "max_per_run": 8,               # cap AI debates per refresh to stay inside the free Gemini quota
    },
    "history_days": 760,                # prices sent to the engine (enough for the 200-day average)
}


class IndiaAnalysisStep:
    def __init__(self, db: Database, engine: Engine, cfg: dict[str, Any] | None = None, ai_configured: bool = False,
                 today: Callable[[], date] | None = None, is_engine_down: Callable[[Exception], bool] | None = None):
        self.db = db
        self.engine = engine
        self.cfg = {**DEFAULTS, **(cfg or {})}
        self.cfg["deep"] = {**DEFAULTS["deep"], **((cfg or {}).get("deep") or {})}
        self.ai_configured = ai_configured
        self._today = today or (lambda: ist_now().date())
        self._is_engine_down = is_engine_down or (lambda e: type(e).__name__ in ("EngineUnavailable", "EngineDown"))
        self._lock = threading.Lock()
        self.progress: dict[str, Any] = {}

    @property
    def busy(self) -> bool:
        return self._lock.locked()

    # ── called by the Refresher after prices and quality checks ──
    def __call__(self, run_id: int, symbol_ids: list[str], summary: RefreshSummary, market: str) -> None:
        try:
            self._call(run_id, symbol_ids, summary, market)
        finally:
            self.progress = {}

    def _call(self, run_id: int, symbol_ids: list[str], summary: RefreshSummary, market: str) -> None:
        if not self.cfg.get("enabled", True):
            return
        ids = [s for s in symbol_ids if s.startswith("IN:")]
        if not ids:
            return
        with self._lock:
            allowed = self.ai_configured and getattr(summary, "ai", True)
            deep_budget = int(self.cfg["deep"]["max_per_run"]) if allowed else 0
            failures = 0
            if not self.ai_configured:
                summary.analysis_notes.append("No AI key set (GEMINI_API_KEY): India analysis ran without the AI debate")
            elif not allowed:
                summary.analysis_notes.append("Quick refresh: no AI debates (they run in the scheduled refresh, or per stock)")
            for n, sid in enumerate(ids):
                mode = self._deep_mode(sid, market) if deep_budget > 0 else False
                self.progress = {"step": "analysis", "done": n, "total": len(ids), "symbol": sid, "ai": bool(mode)}
                try:
                    stored = self._analyse(sid, run_id, mode)
                except Exception as e:  # noqa: BLE001
                    if self._is_engine_down(e):
                        summary.analysis_notes.append(f"India engine unavailable: {e}")
                        summary.analysis_failed.extend(i for i in ids[ids.index(sid):])
                        return
                    log.exception("India analysis failed for %s", sid)
                    summary.analysis_failed.append(f"{sid}: {e}")
                    continue
                if stored is None:
                    continue
                summary.analysed += 1
                if stored["deep"]:
                    summary.deep_analysed += 1
                if stored["deep"] or stored.get("ai_failed"):
                    deep_budget -= 1  # an attempted debate uses the budget (and the AI quota) even if it failed
                failures = failures + 1 if stored.get("ai_failed") else 0
                if failures >= 2 and deep_budget > 0:
                    deep_budget = 0
                    summary.analysis_notes.append("AI debate stopped for this run after two failures in a row")
                if stored.get("ai_failed"):
                    note = next((n for n in stored.get("notes", []) if n.startswith("AI debate failed")), "AI debate failed")
                    if stored["ai_failed"] == "quota":
                        deep_budget = 0  # daily free quota used up: no more AI debates this run
                        summary.analysis_notes.append(f"{note}; AI debate paused until tomorrow's quota")
                    elif stored["ai_failed"] == "model":
                        deep_budget = 0  # wrong model name: every further call would fail the same way
                        summary.analysis_notes.append(f"{note}; AI debate stopped for this run")
                    elif note not in summary.analysis_notes:
                        summary.analysis_notes.append(f"{sid}: {note}")

    # ── one stock on demand (page button) ───────────────────
    def analyse_now(self, symbol_id: str, deep: bool = True) -> dict[str, Any] | None:
        if not self._lock.acquire(blocking=False):
            raise RuntimeError("an India analysis is already running")
        try:
            return self._analyse(symbol_id, None, deep and self.ai_configured)
        finally:
            self._lock.release()

    # ── internals ────────────────────────────────────────────
    def _deep_mode(self, sid: str, market: str) -> bool | str:
        d = self.cfg["deep"]
        last_deep = self.db.latest_analysis(sid, deep_only=True)
        if market == "ALL" and d.get("weekly_full_run") and self._today().weekday() == 5:
            done_today = last_deep is not None and _ist_date(last_deep.get("analyzed_at")) == self._today()
            return "if_changed" if done_today else True
        if last_deep is None:
            return bool(d.get("first_time"))
        if d.get("on_verdict_change"):
            return "if_changed"
        return False

    def _payload(self, sid: str, deep: bool | str) -> dict[str, Any] | None:
        info = self.db.get_symbol(sid)
        if info is None:
            return None
        start = self._today() - timedelta(days=int(self.cfg["history_days"]))
        bars = self.db.get_prices(sid, start=start)
        if bars.empty:
            return None
        bars = bars.astype({"date": str})[["date", "open", "high", "low", "close", "volume"]]

        holdings, capital = [], 0.0
        for p in self.db.current_positions():
            if p.get("market") != "IN":
                continue
            last = self.db.fetch_all("SELECT close FROM prices_daily WHERE symbol_id = ? ORDER BY date DESC LIMIT 1",
                                     [p["symbol_id"]])
            price = float(last[0][0]) if last else (p.get("last_price") or 0.0)
            capital += float(p["quantity"]) * price
            holdings.append({"symbol": p["symbol"], "quantity": p["quantity"], "avg_cost": p["avg_cost"],
                             "last_price": price})

        payload: dict[str, Any] = {
            "symbol": info.symbol, "exchange": info.exchange or "NSE", "bars": bars.to_dict(orient="records"),
            "holdings": holdings, "capital": round(capital, 2) or None,
            "sector": info.sector, "industry": info.industry, "deep": deep,
        }
        if deep == "if_changed":
            last_deep = self.db.latest_analysis(sid, deep_only=True)
            payload["previous_verdict"] = (last_deep or {}).get("scorecard_verdict")
        return payload

    def _analyse(self, sid: str, run_id: int | None, deep: bool | str) -> dict[str, Any] | None:
        payload = self._payload(sid, deep)
        if payload is None:
            return None
        result = self.engine.analyze(payload)
        scores = common_scores(result)
        insights = key_insights(result)
        commit = ((self.engine.status() or {}).get("health") or {}).get("engine_commit")
        analysis_id = self.db.save_analysis(
            sid, run_id, ENGINE, commit, bool(result.get("deep")), scores,
            (result.get("scorecard") or {}).get("verdict"), result.get("verdict"), result.get("confidence"),
            insights, result,
        )
        return {"analysis_id": analysis_id, "deep": bool(result.get("deep")), "ai_failed": result.get("ai_failed"),
                "notes": result.get("notes") or [], **scores}
