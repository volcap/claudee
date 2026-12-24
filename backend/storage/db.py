"""DuckDB access. One connection per process, guarded by a lock (DuckDB connections are not thread-safe)."""

from __future__ import annotations

import json
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable

import duckdb
import pandas as pd

from backend.models import IST, Holding, QualityResult, SymbolInfo, utcnow

SCHEMA_PATH = Path(__file__).with_name("schema.sql")

PRICE_COLUMNS = ["date", "open", "high", "low", "close", "adj_close", "volume"]


class Database:
    def __init__(self, path: Path | str):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = duckdb.connect(self.path)
        self._lock = threading.RLock()
        with self._lock:
            self._conn.execute(SCHEMA_PATH.read_text(encoding="utf-8"))
            # One server process owns this file: a run still marked 'running' was cut short by a restart
            self._conn.execute(
                "UPDATE runs SET status = 'failed', finished_at = coalesce(finished_at, started_at), "
                "summary = coalesce(summary, ?::JSON) WHERE status = 'running'",
                [json.dumps({"error": "interrupted: the server stopped before this run finished"})])
            # Repair: before the AI-error fix, a failed AI call was stored as a "HOLD 50%" deep result. Demote those.
            self._conn.execute(
                """
                UPDATE analyses SET deep = false, engine_verdict = NULL, engine_confidence = NULL
                WHERE deep AND ((result->>'synthesis') LIKE '[%error:%' OR (result->>'synthesis') LIKE '[%Error:%')
                """
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ── low-level helpers ────────────────────────────────────
    def execute(self, sql: str, params: Iterable[Any] | None = None) -> None:
        with self._lock:
            self._conn.execute(sql, list(params) if params is not None else None)

    def fetch_df(self, sql: str, params: Iterable[Any] | None = None) -> pd.DataFrame:
        with self._lock:
            return self._conn.execute(sql, list(params) if params is not None else None).df()

    def fetch_all(self, sql: str, params: Iterable[Any] | None = None) -> list[tuple]:
        with self._lock:
            return self._conn.execute(sql, list(params) if params is not None else None).fetchall()

    def fetch_dicts(self, sql: str, params: Iterable[Any] | None = None) -> list[dict[str, Any]]:
        with self._lock:
            cur = self._conn.execute(sql, list(params) if params is not None else None)
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, row)) for row in cur.fetchall()]

    # ── symbols ──────────────────────────────────────────────
    def upsert_symbol(self, s: SymbolInfo) -> None:
        """Insert or update; never blanks out metadata (name, sector) that a source did not supply."""
        self.execute(
            """
            INSERT INTO symbols (symbol_id, market, symbol, name, isin, exchange, series, yf_ticker,
                                 fyers_symbol, currency, sector, industry, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (symbol_id) DO UPDATE SET
                market = excluded.market,
                symbol = excluded.symbol,
                name = COALESCE(excluded.name, symbols.name),
                isin = COALESCE(excluded.isin, symbols.isin),
                exchange = COALESCE(excluded.exchange, symbols.exchange),
                series = COALESCE(excluded.series, symbols.series),
                yf_ticker = COALESCE(excluded.yf_ticker, symbols.yf_ticker),
                fyers_symbol = COALESCE(excluded.fyers_symbol, symbols.fyers_symbol),
                currency = excluded.currency,
                sector = COALESCE(excluded.sector, symbols.sector),
                industry = COALESCE(excluded.industry, symbols.industry),
                updated_at = excluded.updated_at
            """,
            [s.symbol_id, s.market, s.symbol, s.name, s.isin, s.exchange, s.series, s.yf_ticker,
             s.fyers_symbol, s.currency, s.sector, s.industry, utcnow()],
        )

    def get_symbol(self, symbol_id: str) -> SymbolInfo | None:
        rows = self.fetch_dicts("SELECT * FROM symbols WHERE symbol_id = ?", [symbol_id])
        if not rows:
            return None
        r = rows[0]
        r.pop("updated_at", None)
        return SymbolInfo(**r)

    def list_symbols(self, market: str | None = None) -> list[SymbolInfo]:
        sql = "SELECT * FROM symbols"
        params: list[Any] = []
        if market:
            sql += " WHERE market = ?"
            params.append(market)
        out = []
        for r in self.fetch_dicts(sql + " ORDER BY symbol_id", params):
            r.pop("updated_at", None)
            out.append(SymbolInfo(**r))
        return out

    # ── positions ────────────────────────────────────────────
    def replace_positions(self, source: str, holdings: list[Holding]) -> None:
        """Replace every current position from *source* in one transaction."""
        now = utcnow()
        merged: dict[str, Holding] = {}
        for h in holdings:  # the same stock can appear twice (NSE + BSE lots): add quantities, weight costs
            prev = merged.get(h.symbol_id)
            if prev is None:
                merged[h.symbol_id] = h
                continue
            qty = prev.quantity + h.quantity
            cost = None
            if prev.avg_cost is not None and h.avg_cost is not None and qty:
                cost = (prev.avg_cost * prev.quantity + h.avg_cost * h.quantity) / qty
            merged[h.symbol_id] = Holding(
                market=h.market, symbol=h.symbol, quantity=qty, avg_cost=cost, currency=h.currency,
                source=h.source, exchange=prev.exchange or h.exchange, isin=prev.isin or h.isin,
                last_price=h.last_price or prev.last_price,
            )
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                self._conn.execute("DELETE FROM positions_current WHERE source = ?", [source])
                for sid, h in merged.items():
                    self._conn.execute(
                        "INSERT INTO positions_current VALUES (?, ?, ?, ?, ?, ?, ?)",
                        [sid, source, h.quantity, h.avg_cost, h.last_price, h.currency, now],
                    )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def snapshot_positions(self, snapshot_date: date) -> int:
        with self._lock:
            self._conn.execute("DELETE FROM holdings_snapshot WHERE snapshot_date = ?", [snapshot_date])
            self._conn.execute(
                """
                INSERT INTO holdings_snapshot
                SELECT ?, symbol_id, source, quantity, avg_cost, last_price, currency FROM positions_current
                """,
                [snapshot_date],
            )
            return self._conn.execute(
                "SELECT count(*) FROM holdings_snapshot WHERE snapshot_date = ?", [snapshot_date]
            ).fetchone()[0]

    def positions_by_source(self) -> list[dict[str, Any]]:
        """One row per stock per broker, with the stock's details."""
        return self.fetch_dicts(
            """
            SELECT p.symbol_id, p.source, p.quantity, p.avg_cost, p.last_price, p.currency, p.updated_at,
                   s.market, s.symbol, s.name, s.sector, s.exchange, s.isin
            FROM positions_current p LEFT JOIN symbols s USING (symbol_id)
            ORDER BY s.market, p.symbol_id, p.source
            """
        )

    def latest_closes(self) -> dict[str, tuple[Any, Any]]:
        """symbol_id -> (latest stored close, its date)."""
        rows = self.fetch_all(
            "SELECT symbol_id, close, date FROM (SELECT symbol_id, close, date, row_number() OVER "
            "(PARTITION BY symbol_id ORDER BY date DESC) rn FROM prices_daily) WHERE rn = 1")
        return {r[0]: (r[1], r[2]) for r in rows}

    def current_positions(self) -> list[dict[str, Any]]:
        """One row per stock. A stock held at two brokers is combined: quantities added, average cost weighted,
        source joined ("angelone+zerodha"); the per-broker split is kept in "by_source"."""
        rows = self.positions_by_source()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            part = {"source": r["source"], "quantity": r["quantity"], "avg_cost": r["avg_cost"]}
            cur = out.get(r["symbol_id"])
            if cur is None:
                out[r["symbol_id"]] = {**r, "by_source": [part]}
                continue
            cur["by_source"].append(part)
            costed = [b for b in cur["by_source"] if b["avg_cost"] is not None and b["quantity"]]
            cq = sum(b["quantity"] for b in costed)
            cur["avg_cost"] = sum(b["avg_cost"] * b["quantity"] for b in costed) / cq if cq else None
            cur["quantity"] = sum(b["quantity"] for b in cur["by_source"])
            cur["source"] = "+".join(sorted({b["source"] for b in cur["by_source"]}))
            cur["last_price"] = cur["last_price"] or r["last_price"]
            cur["updated_at"] = max(cur["updated_at"], r["updated_at"])
        return list(out.values())

    def position_symbol_ids(self, market: str | None = None) -> list[str]:
        sql = "SELECT DISTINCT p.symbol_id FROM positions_current p JOIN symbols s USING (symbol_id)"
        params: list[Any] = []
        if market:
            sql += " WHERE s.market = ?"
            params.append(market)
        return [r[0] for r in self.fetch_all(sql + " ORDER BY 1", params)]

    # ── prices ───────────────────────────────────────────────
    def upsert_prices(self, symbol_id: str, bars: pd.DataFrame, source: str) -> int:
        if bars is None or bars.empty:
            return 0
        df = bars.copy()
        for col in PRICE_COLUMNS:
            if col not in df.columns:
                df[col] = None
        df = df[PRICE_COLUMNS]
        df["date"] = pd.to_datetime(df["date"]).dt.date
        df = df.drop_duplicates(subset="date", keep="last")
        df.insert(0, "symbol_id", symbol_id)
        df["source"] = source
        df["fetched_at"] = utcnow()
        with self._lock:
            self._conn.register("incoming_bars", df)
            try:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO prices_daily
                    SELECT symbol_id, date, open, high, low, close, adj_close, volume, source, fetched_at
                    FROM incoming_bars
                    """
                )
            finally:
                self._conn.unregister("incoming_bars")
        return len(df)

    def delete_prices(self, symbol_id: str) -> None:
        self.execute("DELETE FROM prices_daily WHERE symbol_id = ?", [symbol_id])

    def get_prices(self, symbol_id: str, start: date | None = None) -> pd.DataFrame:
        sql = "SELECT date, open, high, low, close, adj_close, volume, source FROM prices_daily WHERE symbol_id = ?"
        params: list[Any] = [symbol_id]
        if start:
            sql += " AND date >= ?"
            params.append(start)
        df = self.fetch_df(sql + " ORDER BY date", params)
        if not df.empty:
            df["date"] = pd.to_datetime(df["date"]).dt.date
        return df

    def price_range(self, symbol_id: str) -> tuple[date | None, date | None, int]:
        row = self.fetch_all(
            "SELECT min(date), max(date), count(*) FROM prices_daily WHERE symbol_id = ?", [symbol_id]
        )[0]
        return row[0], row[1], row[2]

    def upsert_actions(self, symbol_id: str, actions: pd.DataFrame, source: str) -> None:
        if actions is None or actions.empty:
            return
        for r in actions.itertuples(index=False):
            self.execute(
                "INSERT OR REPLACE INTO corporate_actions VALUES (?, ?, ?, ?, ?)",
                [symbol_id, pd.Timestamp(r.date).date(), r.action, float(r.value), source],
            )

    def split_dates(self, symbol_id: str) -> list[date]:
        return [r[0] for r in self.fetch_all(
            "SELECT date FROM corporate_actions WHERE symbol_id = ? AND action = 'split' ORDER BY date", [symbol_id]
        )]

    # ── tokens ───────────────────────────────────────────────
    def save_token(self, provider: str, access_token: str, user_id: str | None = None,
                   created_at: datetime | None = None) -> None:
        created = created_at or datetime.now(IST)
        self.execute(
            "INSERT OR REPLACE INTO auth_tokens VALUES (?, ?, ?, ?)",
            [provider, access_token, user_id, created],
        )

    def get_token(self, provider: str) -> dict[str, Any] | None:
        rows = self.fetch_dicts("SELECT * FROM auth_tokens WHERE provider = ?", [provider])
        return rows[0] if rows else None

    def delete_token(self, provider: str) -> None:
        self.execute("DELETE FROM auth_tokens WHERE provider = ?", [provider])

    # ── runs and quality ─────────────────────────────────────
    def start_run(self, kind: str) -> int:
        with self._lock:
            return self._conn.execute(
                "INSERT INTO runs (kind, started_at, status) VALUES (?, ?, 'running') RETURNING run_id",
                [kind, utcnow()],
            ).fetchone()[0]

    def finish_run(self, run_id: int, status: str, summary: dict[str, Any]) -> None:
        self.execute(
            "UPDATE runs SET finished_at = ?, status = ?, summary = ? WHERE run_id = ?",
            [utcnow(), status, json.dumps(summary, default=str), run_id],
        )

    def get_run(self, run_id: int) -> dict[str, Any] | None:
        rows = self.fetch_dicts("SELECT * FROM runs WHERE run_id = ?", [run_id])
        if not rows:
            return None
        r = rows[0]
        if isinstance(r.get("summary"), str):
            r["summary"] = json.loads(r["summary"])
        return r

    def recent_runs(self, limit: int = 10) -> list[dict[str, Any]]:
        rows = self.fetch_dicts("SELECT * FROM runs ORDER BY run_id DESC LIMIT ?", [limit])
        for r in rows:
            if isinstance(r.get("summary"), str):
                r["summary"] = json.loads(r["summary"])
        return rows

    def save_quality(self, run_id: int, symbol_id: str, results: list[QualityResult]) -> None:
        now = utcnow()
        for q in results:
            self.execute(
                "INSERT OR REPLACE INTO data_quality VALUES (?, ?, ?, ?, ?, ?)",
                [run_id, symbol_id, q.check, q.status, q.detail, now],
            )

    def latest_quality(self) -> list[dict[str, Any]]:
        """The most recent quality result of every check, per symbol."""
        return self.fetch_dicts(
            """
            SELECT symbol_id, check_name, status, detail, checked_at FROM (
                SELECT *, row_number() OVER (PARTITION BY symbol_id, check_name ORDER BY checked_at DESC, run_id DESC) AS rn
                FROM data_quality
            ) WHERE rn = 1
            ORDER BY symbol_id, check_name
            """
        )

    # ── analyses ─────────────────────────────────────────────
    def save_analysis(self, symbol_id: str, run_id: int | None, engine: str, engine_commit: str | None, deep: bool,
                      scores: dict[str, Any], scorecard_verdict: str | None, engine_verdict: str | None,
                      engine_confidence: int | None, insights: list[str], result: dict[str, Any]) -> int:
        with self._lock:
            return self._conn.execute(
                """
                INSERT INTO analyses (symbol_id, run_id, engine, engine_commit, analyzed_at, deep, technical,
                                      fundamental, news, views, scorecard_verdict, engine_verdict, engine_confidence,
                                      insights, result)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING analysis_id
                """,
                [symbol_id, run_id, engine, engine_commit, utcnow(), deep, scores.get("technical"),
                 scores.get("fundamental"), scores.get("news"), json.dumps(scores.get("views"), default=str),
                 scorecard_verdict, engine_verdict, engine_confidence, json.dumps(insights),
                 json.dumps(result, default=str)],
            ).fetchone()[0]

    @staticmethod
    def _decode_analysis(row: dict[str, Any], full: bool) -> dict[str, Any]:
        for k in ("views", "insights", "result"):
            if isinstance(row.get(k), str):
                row[k] = json.loads(row[k])
        if not full:
            row.pop("result", None)
        return row

    def latest_analyses(self) -> list[dict[str, Any]]:
        """Latest analysis per symbol, plus the latest deep one's AI verdict if the latest was quick."""
        rows = self.fetch_dicts(
            """
            SELECT a.*, d.engine_verdict AS last_deep_verdict, d.engine_confidence AS last_deep_confidence,
                   d.analyzed_at AS last_deep_at
            FROM (SELECT *, row_number() OVER (PARTITION BY symbol_id ORDER BY analysis_id DESC) rn FROM analyses) a
            LEFT JOIN (SELECT symbol_id, engine_verdict, engine_confidence, analyzed_at,
                              row_number() OVER (PARTITION BY symbol_id ORDER BY analysis_id DESC) rn
                       FROM analyses WHERE deep) d ON d.symbol_id = a.symbol_id AND d.rn = 1
            WHERE a.rn = 1 ORDER BY a.symbol_id
            """
        )
        return [self._decode_analysis(r, full=False) for r in rows]

    def latest_analysis(self, symbol_id: str, deep_only: bool = False) -> dict[str, Any] | None:
        sql = "SELECT * FROM analyses WHERE symbol_id = ?" + (" AND deep" if deep_only else "")
        rows = self.fetch_dicts(sql + " ORDER BY analysis_id DESC LIMIT 1", [symbol_id])
        return self._decode_analysis(rows[0], full=True) if rows else None

    def analysis_history(self, symbol_id: str, limit: int = 60) -> list[dict[str, Any]]:
        rows = self.fetch_dicts(
            "SELECT analysis_id, analyzed_at, deep, technical, fundamental, news, views, scorecard_verdict, "
            "engine_verdict FROM analyses WHERE symbol_id = ? ORDER BY analysis_id DESC LIMIT ?", [symbol_id, limit])
        return [self._decode_analysis(r, full=False) for r in rows]


    # ── Discover: stock list ─────────────────────────────────
    def replace_universe(self, rows: list[dict[str, Any]]) -> int:
        """Replace the NSE stock list. rows: symbol, name, isin, series, industry, nifty500."""
        now = utcnow()
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                self._conn.execute("DELETE FROM universe")
                if rows:
                    self._conn.executemany(
                        "INSERT INTO universe VALUES (?, ?, ?, ?, ?, ?, ?)",
                        [[r["symbol"], r.get("name"), r.get("isin"), r.get("series"), r.get("industry"),
                          bool(r.get("nifty500")), now] for r in rows])
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return len(rows)

    def universe_row(self, symbol: str) -> dict[str, Any] | None:
        rows = self.fetch_dicts("SELECT * FROM universe WHERE symbol = ?", [symbol.upper()])
        return rows[0] if rows else None

    def universe_counts(self) -> dict[str, Any]:
        total, n500, updated = self.fetch_all(
            "SELECT count(*), count(*) FILTER (WHERE nifty500), max(updated_at) FROM universe")[0]
        return {"stocks": total, "nifty500": n500, "updated_at": updated}

    # ── Discover: watchlist ──────────────────────────────────
    def watchlist_ids(self) -> list[str]:
        return [r[0] for r in self.fetch_all("SELECT symbol_id FROM watchlist ORDER BY added_at")]

    def add_watch(self, symbol_id: str, note: str | None = None) -> None:
        self.execute("INSERT INTO watchlist VALUES (?, ?, ?) ON CONFLICT (symbol_id) DO UPDATE SET note = "
                     "coalesce(excluded.note, watchlist.note)", [symbol_id, utcnow(), note])

    def remove_watch(self, symbol_id: str) -> bool:
        with self._lock:
            n = self._conn.execute("SELECT count(*) FROM watchlist WHERE symbol_id = ?", [symbol_id]).fetchone()[0]
            self._conn.execute("DELETE FROM watchlist WHERE symbol_id = ?", [symbol_id])
        return bool(n)

    # ── Discover: screener inputs ────────────────────────────
    def save_screener_metrics(self, symbol: str, metrics: dict[str, Any]) -> None:
        self.execute(
            "INSERT INTO screener_snapshot (symbol, metrics, prices_at) VALUES (?, ?, ?) ON CONFLICT (symbol) "
            "DO UPDATE SET metrics = excluded.metrics, prices_at = excluded.prices_at",
            [symbol, json.dumps(metrics, default=str), utcnow()])

    def save_screener_fundamentals(self, symbol: str, fundamentals: dict[str, Any]) -> None:
        self.execute(
            "INSERT INTO screener_snapshot (symbol, fundamentals, fundamentals_at) VALUES (?, ?, ?) "
            "ON CONFLICT (symbol) DO UPDATE SET fundamentals = excluded.fundamentals, "
            "fundamentals_at = excluded.fundamentals_at",
            [symbol, json.dumps(fundamentals, default=str), utcnow()])

    def screener_rows(self) -> list[dict[str, Any]]:
        rows = self.fetch_dicts("SELECT * FROM screener_snapshot")
        for r in rows:
            for k in ("metrics", "fundamentals"):
                r[k] = json.loads(r[k]) if isinstance(r[k], str) else (r[k] or {})
        return rows

    def fundamentals_age(self) -> dict[str, datetime]:
        return {r[0]: r[1] for r in self.fetch_all(
            "SELECT symbol, fundamentals_at FROM screener_snapshot WHERE fundamentals_at IS NOT NULL")}

    # ── key/value bookkeeping ────────────────────────────────
    def set_meta(self, key: str, value: Any) -> None:
        self.execute("INSERT INTO meta_kv VALUES (?, ?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value, "
                     "updated_at = excluded.updated_at", [key, json.dumps(value, default=str), utcnow()])

    def get_meta(self, key: str) -> Any:
        rows = self.fetch_all("SELECT value FROM meta_kv WHERE key = ?", [key])
        if not rows:
            return None
        v = rows[0][0]
        return json.loads(v) if isinstance(v, str) else v
