from datetime import datetime, timezone

from backend.config import load_yaml
from backend.models import IST
from backend.scheduler import catch_up, last_fire_time, missed_market
from tests.conftest import FakeSource

SCHEDULE = load_yaml(__import__("backend.config", fromlist=["CONFIG_DIR"]).CONFIG_DIR / "settings.yaml")["schedule"]


def add_run(db, kind, started_ist, status="ok"):
    started_utc = started_ist.astimezone(timezone.utc).replace(tzinfo=None)
    db.execute("INSERT INTO runs (kind, started_at, finished_at, status) VALUES (?, ?, ?, ?)",
               [kind, started_utc, started_utc, status])


def test_last_fire_time():
    now = datetime(2026, 12, 19, 10, 0, tzinfo=IST)  # Saturday morning
    assert last_fire_time(SCHEDULE["india_refresh"], "Asia/Kolkata", now) == datetime(2026, 12, 18, 16, 45, tzinfo=IST)
    assert last_fire_time(SCHEDULE["us_refresh"], "Asia/Kolkata", now) == datetime(2026, 12, 19, 3, 15, tzinfo=IST)
    assert last_fire_time(SCHEDULE["weekly_full"], "Asia/Kolkata", now) == datetime(2026, 12, 19, 8, 30, tzinfo=IST)


def test_everything_missed_means_full_refresh(db):
    assert missed_market(db, SCHEDULE, datetime(2026, 12, 19, 10, 0, tzinfo=IST)) == "ALL"


def test_covered_by_recent_full_refresh(db):
    add_run(db, "refresh_all", datetime(2026, 12, 19, 9, 0, tzinfo=IST))
    assert missed_market(db, SCHEDULE, datetime(2026, 12, 19, 10, 0, tzinfo=IST)) is None


def test_only_india_missed(db):
    add_run(db, "refresh_all", datetime(2026, 12, 12, 9, 0, tzinfo=IST))   # last Saturday's weekly
    add_run(db, "refresh_us", datetime(2026, 12, 16, 3, 20, tzinfo=IST))   # this morning's US run
    assert missed_market(db, SCHEDULE, datetime(2026, 12, 16, 18, 0, tzinfo=IST)) == "IN"


def test_failed_runs_do_not_count(db):
    add_run(db, "refresh_all", datetime(2026, 12, 19, 9, 0, tzinfo=IST), status="failed")
    assert missed_market(db, SCHEDULE, datetime(2026, 12, 19, 10, 0, tzinfo=IST)) == "ALL"


def test_catch_up_starts_a_run(db, settings):
    from backend.pipeline.refresh import Refresher

    refresher = Refresher(db, settings, source_provider=lambda: (lambda info: [FakeSource("yfinance")]),
                          metadata_fetch=None)
    market = catch_up(refresher, SCHEDULE)
    assert market in ("ALL", "IN", "US")
    import time
    for _ in range(100):
        if not refresher.busy:
            break
        time.sleep(0.02)
    assert db.recent_runs(1)[0]["kind"].startswith("refresh_")
