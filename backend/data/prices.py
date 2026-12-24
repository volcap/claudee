"""Daily price sources. Each returns bars (date, open, high, low, close, adj_close, volume) and corporate actions."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Callable, Protocol

import pandas as pd

from backend.models import IST, SymbolInfo

BAR_COLUMNS = ["date", "open", "high", "low", "close", "adj_close", "volume"]
ACTION_COLUMNS = ["date", "action", "value"]


@dataclass
class PriceData:
    bars: pd.DataFrame
    actions: pd.DataFrame = field(default_factory=lambda: pd.DataFrame(columns=ACTION_COLUMNS))
    source: str = ""


class PriceSource(Protocol):
    name: str

    def supports(self, info: SymbolInfo) -> bool: ...

    def fetch(self, info: SymbolInfo, start: date, end: date) -> PriceData: ...


class SourceError(RuntimeError):
    """A source could not deliver data (network, auth, rate limit). Distinct from 'no data exists'."""


def empty_bars() -> pd.DataFrame:
    return pd.DataFrame(columns=BAR_COLUMNS)


def _retry(fn: Callable[[], Any], retries: int, pause: float) -> Any:
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001 - re-raised as SourceError below
            last = e
            if attempt < retries:
                time.sleep(pause * (2 ** attempt))
    raise SourceError(str(last)) from last


# ── yfinance ─────────────────────────────────────────────────
class YFinanceSource:
    """Yahoo Finance via yfinance. OHLC from Yahoo is already split-adjusted; adj_close also adjusts for dividends."""

    name = "yfinance"

    def __init__(self, retries: int = 2, pause: float = 0.6, ticker_factory: Callable[[str], Any] | None = None):
        self.retries = retries
        self.pause = pause
        self._ticker_factory = ticker_factory

    def supports(self, info: SymbolInfo) -> bool:
        return bool(info.yf_ticker)

    def _ticker(self, symbol: str) -> Any:
        if self._ticker_factory:
            return self._ticker_factory(symbol)
        import yfinance as yf

        return yf.Ticker(symbol)

    def fetch(self, info: SymbolInfo, start: date, end: date) -> PriceData:
        """Fetch [start, end]. Two fallbacks for patchy Yahoo data: if the series is empty or starts well after
        *start*, ask again for the full history (period="max"); for Indian stocks, also try the other exchange
        (.NS <-> .BO). The longest series wins."""
        best = self._fetch_ticker(info.yf_ticker, start, end)
        if self._short(best, start):
            for ticker in self._alternates(info.yf_ticker):
                candidate = self._fetch_ticker(ticker, start, end, period_max=(ticker == info.yf_ticker))
                if len(candidate.bars) > len(best.bars):
                    best = candidate
                if not self._short(best, start):
                    break
        return best

    @staticmethod
    def _short(data: PriceData, start: date, slack_days: int = 45) -> bool:
        return data.bars.empty or (data.bars["date"].iloc[0] - start).days > slack_days

    @staticmethod
    def _alternates(ticker: str) -> list[str]:
        out = [ticker]  # same ticker again, asking for the full history
        if ticker.endswith(".NS"):
            out.append(ticker[:-3] + ".BO")
        elif ticker.endswith(".BO"):
            out.append(ticker[:-3] + ".NS")
        return out

    def _fetch_ticker(self, ticker: str, start: date, end: date, period_max: bool = False) -> PriceData:
        def call() -> pd.DataFrame:
            t = self._ticker(ticker)
            if period_max:
                return t.history(period="max", interval="1d", auto_adjust=False, actions=True, raise_errors=True)
            return t.history(start=start.isoformat(), end=(end + timedelta(days=1)).isoformat(), interval="1d",
                             auto_adjust=False, actions=True, raise_errors=True)

        try:
            hist = _retry(call, self.retries, self.pause)
        except SourceError as e:
            msg = str(e).lower()
            if "no data" in msg or "delisted" in msg or "no price data" in msg or "not found" in msg:
                return PriceData(bars=empty_bars(), source=self.name)
            raise
        time.sleep(self.pause)
        bars, actions = _yf_bars(hist), _yf_actions(hist)
        if period_max:
            bars = bars[(bars["date"] >= start) & (bars["date"] <= end)].reset_index(drop=True)
            if not actions.empty:
                actions = actions[(actions["date"] >= start) & (actions["date"] <= end)].reset_index(drop=True)
        return PriceData(bars=bars, actions=actions, source=self.name)


def _yf_bars(hist: pd.DataFrame) -> pd.DataFrame:
    if hist is None or hist.empty:
        return empty_bars()
    df = hist.rename(columns={"Open": "open", "High": "high", "Low": "low", "Close": "close",
                              "Adj Close": "adj_close", "Volume": "volume"})
    idx = pd.DatetimeIndex(hist.index)
    df = df.assign(date=[d.date() for d in idx])  # index is in the exchange's own time zone
    if "adj_close" not in df.columns:
        df["adj_close"] = df["close"]
    df = df[BAR_COLUMNS].dropna(subset=["close"])
    return df.reset_index(drop=True)


def _yf_actions(hist: pd.DataFrame) -> pd.DataFrame:
    rows = []
    if hist is not None and not hist.empty:
        idx = pd.DatetimeIndex(hist.index)
        if "Stock Splits" in hist.columns:
            for d, v in zip(idx, hist["Stock Splits"]):
                if v and v != 0:
                    rows.append({"date": d.date(), "action": "split", "value": float(v)})
        if "Dividends" in hist.columns:
            for d, v in zip(idx, hist["Dividends"]):
                if v and v != 0:
                    rows.append({"date": d.date(), "action": "dividend", "value": float(v)})
    return pd.DataFrame(rows, columns=ACTION_COLUMNS)


# ── Fyers ────────────────────────────────────────────────────
class FyersSource:
    """Fyers API v3 daily candles for NSE symbols. Needs today's access token. Requests are split into
    windows of at most `chunk_days` calendar days."""

    name = "fyers"

    def __init__(self, app_id: str, access_token: str, chunk_days: int = 360, retries: int = 2,
                 pause: float = 0.6, model_factory: Callable[[str, str], Any] | None = None):
        self.app_id = app_id
        self.access_token = access_token
        self.chunk_days = chunk_days
        self.retries = retries
        self.pause = pause
        self._model_factory = model_factory
        self._model: Any = None

    def supports(self, info: SymbolInfo) -> bool:
        return bool(info.fyers_symbol)

    def _client(self) -> Any:
        if self._model is None:
            if self._model_factory:
                self._model = self._model_factory(self.app_id, self.access_token)
            else:
                from fyers_apiv3 import fyersModel

                self._model = fyersModel.FyersModel(client_id=self.app_id, token=self.access_token,
                                                    is_async=False, log_path="")
        return self._model

    def fetch(self, info: SymbolInfo, start: date, end: date) -> PriceData:
        frames = []
        window_start = start
        while window_start <= end:
            window_end = min(window_start + timedelta(days=self.chunk_days - 1), end)
            payload = {
                "symbol": info.fyers_symbol, "resolution": "D", "date_format": "1",
                "range_from": window_start.isoformat(), "range_to": window_end.isoformat(), "cont_flag": "1",
            }

            def call() -> dict:
                resp = self._client().history(data=payload)
                if not isinstance(resp, dict):
                    raise SourceError(f"unexpected Fyers response: {resp!r}")
                status = resp.get("s")
                if status in ("ok", "no_data"):
                    return resp
                raise SourceError(f"Fyers error {resp.get('code')}: {resp.get('message')}")

            resp = _retry(call, self.retries, self.pause)
            candles = resp.get("candles") or []
            if candles:
                frames.append(pd.DataFrame(candles, columns=["ts", "open", "high", "low", "close", "volume"]))
            window_start = window_end + timedelta(days=1)
            time.sleep(self.pause)

        if not frames:
            return PriceData(bars=empty_bars(), source=self.name)
        df = pd.concat(frames, ignore_index=True)
        df["date"] = [datetime.fromtimestamp(int(t), IST).date() for t in df["ts"]]
        df["adj_close"] = df["close"]  # unadjusted for dividends; splits are handled by adjust_for_splits
        df = df[BAR_COLUMNS].drop_duplicates(subset="date", keep="last").sort_values("date")
        return PriceData(bars=df.reset_index(drop=True), source=self.name)


# ── split adjustment for unadjusted series ───────────────────
def adjust_for_splits(bars: pd.DataFrame, splits: list[tuple[date, float]], tolerance: float = 0.25) -> tuple[pd.DataFrame, list[date]]:
    """Back-adjust an unadjusted series for splits/bonuses whose price drop is visible in the data.

    *splits* holds (ex-date, ratio) where ratio = new shares per old share (2.0 for a 1:2 split or 1:1 bonus).
    A split is applied only if the close before the ex-date divided by the close on/after it is within
    *tolerance* of the ratio, so already-adjusted data is never adjusted twice. Returns (bars, applied dates).
    """
    if bars.empty or not splits:
        return bars, []
    df = bars.sort_values("date").reset_index(drop=True).copy()
    applied: list[date] = []
    for ex_date, ratio in sorted(splits):
        if not ratio or ratio <= 0 or abs(ratio - 1.0) < 1e-9:
            continue
        before = df[df["date"] < ex_date]
        after = df[df["date"] >= ex_date]
        if before.empty or after.empty:
            continue
        observed = float(before["close"].iloc[-1]) / float(after["close"].iloc[0])
        if abs(observed / ratio - 1.0) > tolerance:
            continue  # no visible drop: the data is already adjusted, or the split is not in range
        mask = df["date"] < ex_date
        for col in ("open", "high", "low", "close", "adj_close"):
            df.loc[mask, col] = df.loc[mask, col].astype(float) / ratio
        df.loc[mask, "volume"] = df.loc[mask, "volume"].astype(float) * ratio
        applied.append(ex_date)
    return df, applied
