"""Refresh pipeline: holdings -> symbol master -> daily prices -> data-quality checks."""

from __future__ import annotations

import logging
import threading
from dataclasses import asdict
from datetime import date, timedelta
from typing import Callable

from backend.config import Settings
from backend.data.angel_prices import STATUS_KEY as ANGEL_STATUS, AngelSource, ScripMaster
from backend.data.fyers_auth import PROVIDER as FYERS
from backend.data.prices import FyersSource, PriceData, PriceSource, SourceError, YFinanceSource, adjust_for_splits
from backend.data.quality import check_prices, worst_status
from backend.ingest.symbol_master import MetadataFetcher, enrich_metadata, register_holdings, register_watchlist, yfinance_metadata
from backend.ingest.tokens import valid_token
from backend.ingest.angelone import AngelOneClient
from backend.ingest.zerodha import ZerodhaClient
from backend.models import RefreshSummary, SymbolInfo, ist_now
from backend.storage.db import Database

log = logging.getLogger(__name__)

SourceProvider = Callable[[SymbolInfo], list[PriceSource]]
KINDS = {"IN": "refresh_in", "US": "refresh_us", "ALL": "refresh_all"}


class RefreshBusy(RuntimeError):
    pass


def default_source_provider(settings: Settings, db: Database, angelone: AngelOneClient | None = None) -> SourceProvider:
    """Indian stocks: Fyers (if logged in today), then yfinance, with Angel One (if set up) as the backup when Yahoo
    can't supply a stock. prices.angel_prices = "first" puts Angel before Yahoo; "off" leaves it out. US: yfinance."""
    cfg = settings.yaml_config().get("prices", {})
    pause = float(cfg.get("request_pause_seconds", 0.6))
    retries = int(cfg.get("retries", 2))
    yf = YFinanceSource(retries=retries, pause=pause)
    fyers_token = valid_token(db, FYERS) if settings.fyers_configured else None
    fyers = FyersSource(settings.fyers_app_id, fyers_token, chunk_days=int(cfg.get("fyers_chunk_days", 360)),
                        retries=retries, pause=pause) if fyers_token else None

    mode = angel_mode(cfg)
    angel = None
    if angelone is not None and mode != "off":
        angel = AngelSource(angelone, ScripMaster(settings.data_dir), chunk_days=int(cfg.get("angel_chunk_days", 400)),
                            retries=retries, pause=pause)
    order = (fyers, angel, yf) if mode == "first" else (fyers, yf, angel)
    india = [s for s in order if s is not None]

    def provide(info: SymbolInfo) -> list[PriceSource]:
        return india if info.market == "IN" else [yf]

    provide.angel = angel  # type: ignore[attr-defined] - read after the run for the page and the run notes
    return provide


def angel_mode(cfg: dict) -> str:
    """prices.angel_prices: "fallback" (default: only when Yahoo can't supply a stock), "first", or "off"."""
    v = cfg.get("angel_prices", "fallback")
    if v is False or str(v).lower() in ("off", "false", "no", "0"):
        return "off"
    return "first" if str(v).lower() == "first" else "fallback"


class Refresher:
    def __init__(self, db: Database, settings: Settings,
                 source_provider: Callable[[], SourceProvider] | None = None,
                 zerodha: ZerodhaClient | None = None,
                 angelone: AngelOneClient | None = None,
                 actions_source: PriceSource | None = None,
                 metadata_fetch: MetadataFetcher | None = yfinance_metadata,
                 today: Callable[[], date] | None = None,
                 post_steps: list[Callable[[int, list[str], RefreshSummary, str], None]] | None = None):
        self.db = db
        self.settings = settings
        self._source_provider = source_provider or (lambda: default_source_provider(settings, db, self.angelone))
        self.zerodha = zerodha
        self.angelone = angelone
        self.actions_source = actions_source if actions_source is not None else YFinanceSource()
        self.metadata_fetch = metadata_fetch
        self._today = today or (lambda: ist_now().date())
        self._lock = threading.Lock()
        self.progress: dict = {}  # what the running refresh is doing, for the page
        self.quality_cfg = settings.yaml_config().get("quality", {})
        # Steps run after prices and checks, e.g. the India engine analysis
        self.post_steps = list(post_steps or [])

    @property
    def busy(self) -> bool:
        return self._lock.locked()

    # ── public ───────────────────────────────────────────────
    def start(self, market: str = "ALL") -> int:
        """Create the run record and return its id; call run_started() (in a thread) to do the work."""
        market = market.upper()
        if market not in KINDS:
            raise ValueError("market must be IN, US or ALL")
        if not self._lock.acquire(blocking=False):
            raise RefreshBusy("a refresh is already running")
        try:
            return self.db.start_run(KINDS[market])
        except Exception:
            self._lock.release()
            raise

    def run_started(self, run_id: int, market: str = "ALL", ai: bool = True) -> RefreshSummary:
        try:
            return self._run(run_id, market.upper(), ai)
        finally:
            self.progress = {}
            self._lock.release()

    def run(self, market: str = "ALL", ai: bool = True) -> tuple[int, RefreshSummary]:
        run_id = self.start(market)
        return run_id, self.run_started(run_id, market, ai)

    # ── internals ────────────────────────────────────────────
    def _run(self, run_id: int, market: str, ai: bool = True) -> RefreshSummary:
        summary = RefreshSummary(kind=KINDS[market], ai=ai)
        self.progress = {"run_id": run_id, "market": market, "step": "holdings", "ai": ai}
        try:
            today = self._today()
            if market in ("IN", "ALL"):
                self._refresh_zerodha(summary)
                self._refresh_angelone(summary)
            watch_ids = register_watchlist(self.db, self.settings.watchlist())
            watch_ids += [s for s in self.db.watchlist_ids() if self.db.get_symbol(s) is not None]  # added on the page
            self.db.snapshot_positions(today)

            ids = set(self.db.position_symbol_ids(None if market == "ALL" else market))
            ids |= {s for s in watch_ids if market == "ALL" or s.startswith(market + ":")}
            ids_sorted = sorted(ids)
            summary.symbols = len(ids_sorted)

            if self.metadata_fetch:
                try:
                    enrich_metadata(self.db, ids_sorted, self.metadata_fetch)
                except Exception as e:  # noqa: BLE001 - metadata is optional
                    summary.holdings_source_notes.append(f"metadata lookup skipped: {e}")

            provider = self._source_provider()
            for n, sid in enumerate(ids_sorted):
                self.progress = {**self.progress, "step": "prices", "done": n, "total": len(ids_sorted), "symbol": sid}
                info = self.db.get_symbol(sid)
                if info is None:
                    continue
                used, errors = self._load_prices(info, provider, today)
                if used:
                    summary.loaded += 1
                    summary.sources[sid] = used
                else:
                    summary.failed.append(f"{sid}: {'; '.join(errors) or 'no source could supply data'}")
                bars = self.db.get_prices(sid)
                results = check_prices(bars, today, self.settings.history_years, self.db.split_dates(sid),
                                       self.quality_cfg)
                self.db.save_quality(run_id, sid, results)
                worst = worst_status(results)
                if worst == "fail":
                    summary.quality_fails.append(sid)
                elif worst == "warn":
                    summary.quality_warns.append(sid)

            self._note_angel_prices(provider, summary)
            analysable = [s for s in ids_sorted if s not in summary.quality_fails]
            self.progress = {**self.progress, "step": "analysis", "done": 0, "total": len(analysable), "symbol": None}
            for step in self.post_steps:
                try:
                    step(run_id, analysable, summary, market)
                except Exception as e:  # noqa: BLE001 - a failed analysis step never loses the price refresh
                    log.exception("post step failed")
                    summary.analysis_notes.append(f"analysis step failed: {e}")
            self.db.finish_run(run_id, summary.status, asdict(summary))
        except Exception as e:  # noqa: BLE001 - record the failure on the run, then re-raise
            log.exception("refresh failed")
            data = asdict(summary)
            data["error"] = str(e)
            self.db.finish_run(run_id, "failed", data)
            raise
        return summary

    def load_one(self, symbol_id: str) -> dict:
        """Load (or top up) prices for one stock outside a refresh, e.g. a stock picked in the screener.

        Returns the source used, errors, and the data-quality results (not stored: the stored checks belong to
        refresh runs). Raises RefreshBusy while a refresh is running.
        """
        if not self._lock.acquire(blocking=False):
            raise RefreshBusy("a refresh is already running")
        try:
            info = self.db.get_symbol(symbol_id)
            if info is None:
                raise KeyError(symbol_id)
            today = self._today()
            if self.metadata_fetch:
                try:
                    enrich_metadata(self.db, [symbol_id], self.metadata_fetch)
                except Exception:  # noqa: BLE001 - metadata is optional
                    log.exception("metadata lookup failed for %s", symbol_id)
            provider = self._source_provider()
            used, errors = self._load_prices(info, provider, today)
            self._note_angel_prices(provider)
            results = check_prices(self.db.get_prices(symbol_id), today, self.settings.history_years,
                                   self.db.split_dates(symbol_id), self.quality_cfg)
            return {"source": used, "errors": errors, "quality": worst_status(results),
                    "quality_issues": [f"{r.check}: {r.detail}" for r in results if r.status != "pass"]}
        finally:
            self._lock.release()

    def sync_holdings(self) -> list[str]:
        """Fetch holdings from every broker that can be reached now (no prices or analysis). Returns notes."""
        if not self._lock.acquire(blocking=False):
            return ["A refresh is running: the file uses the holdings it has loaded so far"]
        try:
            summary = RefreshSummary(kind="holdings")
            self._refresh_zerodha(summary)
            self._refresh_angelone(summary)
            return summary.holdings_source_notes
        finally:
            self._lock.release()

    def _note_angel_prices(self, provider: SourceProvider, summary: RefreshSummary | None = None) -> None:
        angel: AngelSource | None = getattr(provider, "angel", None)
        if angel is None:
            return
        info = angel.summary()
        if info["state"] == "idle" and not info["detail"]:
            return  # nothing was asked of Angel One (e.g. Fyers supplied everything)
        self.db.set_meta(ANGEL_STATUS, info)
        if summary is not None:
            if angel.used:
                summary.holdings_source_notes.append(f"Angel One prices: {angel.used} stocks")
            if info["detail"]:
                summary.holdings_source_notes.append(info["detail"])

    def _refresh_zerodha(self, summary: RefreshSummary) -> None:
        if self.zerodha is None:
            summary.holdings_source_notes.append("Zerodha not configured: using stored Indian holdings")
            return
        try:
            holdings = self.zerodha.fetch_holdings()
        except PermissionError as e:
            summary.holdings_source_notes.append(f"{e}; using last known Indian holdings")
            return
        except Exception as e:  # noqa: BLE001 - keep going with stored holdings
            summary.holdings_source_notes.append(f"Zerodha holdings failed ({e}); using last known Indian holdings")
            return
        register_holdings(self.db, holdings)
        self.db.replace_positions("zerodha", holdings)
        summary.holdings_source_notes.append(f"Zerodha: {len(holdings)} holdings")

    def _refresh_angelone(self, summary: RefreshSummary) -> None:
        if self.angelone is None:
            return  # not set up: nothing to say
        try:
            holdings = self.angelone.fetch_holdings()
        except PermissionError as e:
            summary.holdings_source_notes.append(f"{e}; using last known Angel One holdings")
            return
        except Exception as e:  # noqa: BLE001 - keep going with stored holdings
            summary.holdings_source_notes.append(f"Angel One holdings failed ({e}); using last known Angel One holdings")
            return
        register_holdings(self.db, holdings)
        self.db.replace_positions("angelone", holdings)
        summary.holdings_source_notes.append(f"Angel One: {len(holdings)} holdings")

    def _stored_source(self, sid: str) -> str | None:
        rows = self.db.fetch_all(
            "SELECT source FROM prices_daily WHERE symbol_id = ? ORDER BY date DESC LIMIT 1", [sid])
        return rows[0][0] if rows else None

    def _load_prices(self, info: SymbolInfo, provider: SourceProvider, today: date) -> tuple[str | None, list[str]]:
        """Fetch prices from the first source that works. Returns (source used, errors)."""
        errors: list[str] = []
        full_start = today - timedelta(days=round(365.25 * self.settings.history_years) + 10)
        first, last, count = self.db.price_range(info.symbol_id)
        stored_source = self._stored_source(info.symbol_id)
        # Stored history much shorter than the target: try a full fetch again (backfill), but never shrink it
        short_history = count > 0 and first is not None and (first - full_start).days > 45

        for src in provider(info):
            if not src.supports(info):
                continue
            # A series always comes from one source: switching source means a full reload
            full = count == 0 or stored_source != src.name or short_history
            start = full_start if full else (last - timedelta(days=7))
            try:
                data = src.fetch(info, start, today)
                if not full and (_needs_full_reload(data, src.name, self._known_actions(info.symbol_id))
                                 or (src.name != "yfinance" and _big_jump(self._last_close(info.symbol_id), data.bars))):
                    # A new split/bonus (or, for sources without corporate actions, a jump that looks like one):
                    # reload the whole series so it can be back-adjusted
                    full, start = True, full_start
                    data = src.fetch(info, start, today)
            except SourceError as e:
                errors.append(f"{src.name}: {e}")
                continue
            if data.bars.empty:
                if full:
                    errors.append(f"{src.name}: no data returned (check the symbol, or the source may be "
                                  "unreachable or rate-limiting)")
                    continue
                return src.name, errors  # up to date, nothing new

            bars, actions = data.bars, data.actions
            if src.name != "yfinance" and full:
                actions = self._actions_from_backup(info, start, today, actions)
                splits = [(r.date, float(r.value)) for r in actions.itertuples() if r.action == "split"]
                bars, applied = adjust_for_splits(bars, splits)
                if applied:
                    log.info("%s: adjusted %s for splits on %s", info.symbol_id, src.name, applied)

            if full and count and stored_source == src.name and _shorter(bars, first, count):
                # The source returned less than we already hold (a bad day at the source): keep what is
                # stored and only add the new rows
                errors.append(f"{src.name}: returned a shorter history than stored; kept the stored history")
            elif full:
                self.db.delete_prices(info.symbol_id)
            self.db.upsert_prices(info.symbol_id, bars, src.name)
            self.db.upsert_actions(info.symbol_id, actions, "yfinance")  # actions always come from Yahoo
            return src.name, errors
        return None, errors

    def _last_close(self, sid: str) -> float | None:
        rows = self.db.fetch_all("SELECT close FROM prices_daily WHERE symbol_id = ? ORDER BY date DESC LIMIT 1", [sid])
        return float(rows[0][0]) if rows and rows[0][0] is not None else None

    def _known_actions(self, sid: str) -> set[tuple[date, str]]:
        return {(r[0], r[1]) for r in self.db.fetch_all(
            "SELECT date, action FROM corporate_actions WHERE symbol_id = ?", [sid])}

    def _actions_from_backup(self, info: SymbolInfo, start: date, end: date, actions):
        """Sources without corporate actions (Fyers) borrow split/dividend dates from yfinance, best effort."""
        if self.actions_source is None or not self.actions_source.supports(info):
            return actions
        try:
            extra: PriceData = self.actions_source.fetch(info, start, end)
        except SourceError:
            return actions
        return extra.actions if actions is None or actions.empty else actions


def _shorter(bars, stored_first: date, stored_count: int) -> bool:
    """True if a freshly fetched full series is clearly shorter than the stored one."""
    if bars is None or bars.empty:
        return True
    return (bars["date"].iloc[0] - stored_first).days > 30 and len(bars) < 0.8 * stored_count


def _big_jump(last_close: float | None, bars, limit: float = 0.35) -> bool:
    """True if the new bars move more than *limit* in one day (or from the last stored close). Indian price bands
    make such moves rare, so in unadjusted data (Fyers, Angel One) it almost always means a split or bonus."""
    if bars is None or bars.empty:
        return False
    closes = [float(c) for c in bars.sort_values("date")["close"] if c is not None and float(c) > 0]
    if last_close:
        closes.insert(0, float(last_close))
    return any(abs(b / a - 1.0) > limit for a, b in zip(closes, closes[1:]))


def _needs_full_reload(data: PriceData, source: str, known: set[tuple[date, str]]) -> bool:
    """An incremental fetch must become a full reload when history changes retroactively: a new split
    (all sources), or a new dividend for Yahoo, whose adjusted close is back-adjusted."""
    if data.actions is None or data.actions.empty:
        return False
    new = {r.action for r in data.actions.itertuples() if (r.date, r.action) not in known}
    return "split" in new or (source == "yfinance" and "dividend" in new)
