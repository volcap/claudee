from __future__ import annotations

import os
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from backend.config import CONFIG_DIR, Settings
from backend.data.prices import ACTION_COLUMNS, PriceData, SourceError, empty_bars
from backend.models import SymbolInfo
from backend.storage.db import Database

TODAY = date(2026, 12, 18)  # a Friday


def pytest_collection_modifyitems(config, items):
    if os.environ.get("RUN_NETWORK_TESTS") == "1":
        return
    skip = pytest.mark.skip(reason="network test: set RUN_NETWORK_TESTS=1")
    for item in items:
        if "network" in item.keywords:
            item.add_marker(skip)


@pytest.fixture
def settings(tmp_path):
    return Settings(_env_file=None, app_username="me", app_password="pw", data_dir=tmp_path,
                    config_dir=CONFIG_DIR, history_years=2, scheduler_enabled=False)


@pytest.fixture
def db():
    d = Database(":memory:")
    yield d
    d.close()


def make_bars(start: date, end: date, price: float = 100.0, drift: float = 0.0005, seed: int = 1,
              split: tuple[date, float] | None = None, adjusted: bool = True) -> pd.DataFrame:
    """Synthetic weekday bars. With *split* and adjusted=False, prices before the ex-date are ratio times higher."""
    days = pd.bdate_range(start, end)
    rng = np.random.default_rng(seed)
    closes = price * np.cumprod(1 + drift + rng.normal(0, 0.01, len(days)))
    df = pd.DataFrame({"date": [d.date() for d in days], "close": closes})
    df["open"] = df["close"] * 0.998
    df["high"] = df["close"] * 1.01
    df["low"] = df["close"] * 0.99
    df["adj_close"] = df["close"]
    df["volume"] = 1_000_000.0
    if split and not adjusted:
        ex, ratio = split
        m = df["date"] < ex
        for col in ("open", "high", "low", "close", "adj_close"):
            df.loc[m, col] *= ratio
        df.loc[m, "volume"] /= ratio
    return df[["date", "open", "high", "low", "close", "adj_close", "volume"]]


class FakeSource:
    """In-memory PriceSource. Serves a fixed series, filtered to the requested window."""

    def __init__(self, name: str, series: dict[str, pd.DataFrame] | None = None,
                 actions: dict[str, pd.DataFrame] | None = None, fail: bool = False, markets=("IN", "US")):
        self.name = name
        self.series = series or {}
        self.actions = actions or {}
        self.fail = fail
        self.markets = markets
        self.calls: list[tuple[str, date, date]] = []

    def supports(self, info: SymbolInfo) -> bool:
        return info.market in self.markets

    def fetch(self, info: SymbolInfo, start: date, end: date) -> PriceData:
        self.calls.append((info.symbol_id, start, end))
        if self.fail:
            raise SourceError(f"{self.name} unavailable")
        bars = self.series.get(info.symbol_id)
        if bars is None:
            return PriceData(bars=empty_bars(), source=self.name)
        win = bars[(bars["date"] >= start) & (bars["date"] <= end)].reset_index(drop=True)
        acts = self.actions.get(info.symbol_id, pd.DataFrame(columns=ACTION_COLUMNS))
        if not acts.empty:
            acts = acts[(acts["date"] >= start) & (acts["date"] <= end)].reset_index(drop=True)
        return PriceData(bars=win, actions=acts, source=self.name)


@pytest.fixture
def two_years_ago():
    return TODAY - timedelta(days=round(365.25 * 2) + 10)
