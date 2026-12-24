"""Background jobs: India refresh after the NSE close, US refresh after the US close, weekly full refresh.
On start, any run missed while the computer was off is caught up."""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from backend.pipeline.refresh import Refresher, RefreshBusy
from backend.storage.db import Database

log = logging.getLogger(__name__)

JOBS = {"india_refresh": "IN", "us_refresh": "US", "weekly_full": "ALL"}


# Screener data: prices on weekday evenings, fundamentals (slow) on Sunday
DISCOVER_JOBS = {"screener_prices": "prices", "screener_full": "all"}


def build_scheduler(refresher: Refresher, schedule_cfg: dict, discover=None, ipo=None, funds=None) -> BackgroundScheduler:
    tz = schedule_cfg.get("timezone", "Asia/Kolkata")
    scheduler = BackgroundScheduler(timezone=tz)
    for job_name, market in JOBS.items():
        spec = schedule_cfg.get(job_name)
        if not spec:
            continue
        scheduler.add_job(
            _run_job, CronTrigger(timezone=tz, **spec), args=[refresher, market], id=job_name,
            name=f"refresh {market}", misfire_grace_time=3 * 3600, coalesce=True, max_instances=1,
        )
    if discover is not None:
        for job_name, kind in DISCOVER_JOBS.items():
            spec = schedule_cfg.get(job_name)
            if spec:
                scheduler.add_job(_run_discover, CronTrigger(timezone=tz, **spec), args=[discover, kind], id=job_name,
                                  name=f"screener {kind}", misfire_grace_time=6 * 3600, coalesce=True, max_instances=1)
    if ipo is not None and schedule_cfg.get("ipo_refresh"):
        scheduler.add_job(_run_ipo, CronTrigger(timezone=tz, **schedule_cfg["ipo_refresh"]), args=[ipo], id="ipo_refresh",
                          name="IPO list and GMP", misfire_grace_time=3 * 3600, coalesce=True, max_instances=1)
    if funds is not None:
        for job_name, fn in (("shareholding_refresh", "refresh_shareholding"), ("mf_refresh", "refresh_mf")):
            spec = schedule_cfg.get(job_name)
            if spec:
                scheduler.add_job(_run_funds, CronTrigger(timezone=tz, **spec), args=[funds, fn], id=job_name, name=job_name,
                                  misfire_grace_time=6 * 3600, coalesce=True, max_instances=1)
    return scheduler


def _run_funds(funds, fn: str) -> None:
    try:
        result = getattr(funds, fn)()
        log.info("scheduled %s: %s", fn, result.get("status"))
    except Exception:  # noqa: BLE001 - busy or failed: never kill the scheduler thread
        log.exception("scheduled %s skipped or failed", fn)


def _run_ipo(ipo) -> None:
    try:
        result = ipo.refresh()
        log.info("scheduled IPO refresh: %s", result.get("status"))
    except Exception:  # noqa: BLE001 - busy or failed: never kill the scheduler thread
        log.exception("scheduled IPO refresh skipped or failed")


def _run_discover(discover, kind: str) -> None:
    try:
        result = discover.run(kind)
        log.info("scheduled screener update (%s): %s", kind, result.get("status"))
    except Exception:  # noqa: BLE001 - busy or failed: never kill the scheduler thread
        log.exception("scheduled screener update %s skipped or failed", kind)


def _run_job(refresher: Refresher, market: str) -> None:
    try:
        run_id, summary = refresher.run(market)
        log.info("scheduled refresh %s (run %s): %s", market, run_id, summary.status)
    except RefreshBusy:
        log.warning("scheduled refresh %s skipped: another refresh is running", market)
    except Exception:  # noqa: BLE001 - never kill the scheduler thread
        log.exception("scheduled refresh %s failed", market)


# ── catch-up after the computer was off ──────────────────────
# Which finished runs count as covering each job
_COVERS = {"IN": {"refresh_in", "refresh_all"}, "US": {"refresh_us", "refresh_all"}, "ALL": {"refresh_all"}}


def last_fire_time(spec: dict, tz: str, now: datetime) -> datetime | None:
    """The most recent time (<= now) a cron job would have fired, looking back up to 8 days."""
    trigger = CronTrigger(timezone=tz, **spec)
    prev, t = None, trigger.get_next_fire_time(None, now - timedelta(days=8))
    while t is not None and t <= now:
        prev = t
        t = trigger.get_next_fire_time(t, t + timedelta(seconds=1))
    return prev


def missed_market(db: Database, schedule_cfg: dict, now: datetime | None = None) -> str | None:
    """The market to refresh now because a scheduled run was missed (computer off), or None.

    A job counts as done if an 'ok' or 'partial' run of a covering kind started after its last fire time.
    """
    tz = schedule_cfg.get("timezone", "Asia/Kolkata")
    now = now or datetime.now(ZoneInfo(tz))
    runs = [r for r in db.recent_runs(50) if r["status"] in ("ok", "partial")]
    missed: set[str] = set()
    for job_name, market in JOBS.items():
        spec = schedule_cfg.get(job_name)
        if not spec:
            continue
        fired = last_fire_time(spec, tz, now)
        if fired is None:
            continue
        fired_utc = fired.astimezone(timezone.utc).replace(tzinfo=None)  # runs store naive UTC
        if not any(r["kind"] in _COVERS[market] and r["started_at"] >= fired_utc for r in runs):
            missed.add(market)
    if not missed:
        return None
    if "ALL" in missed or missed == {"IN", "US"}:
        return "ALL"
    return missed.pop()


def catch_up(refresher: Refresher, schedule_cfg: dict) -> str | None:
    """Run a missed refresh in a background thread. Returns the market started, if any."""
    market = missed_market(refresher.db, schedule_cfg)
    if market is None:
        return None
    try:
        run_id = refresher.start(market)
    except RefreshBusy:
        return None
    log.info("catching up missed %s refresh (run %s)", market, run_id)
    threading.Thread(target=_finish, args=(refresher, run_id, market), daemon=True).start()
    return market


def _finish(refresher: Refresher, run_id: int, market: str) -> None:
    try:
        refresher.run_started(run_id, market)
    except Exception:  # noqa: BLE001 - the run record holds the error
        log.exception("catch-up refresh %s failed", market)
