"""Funds & FII: institutional shareholding by quarter (NSE) and mutual fund portfolios by month (fund houses)."""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable

import pandas as pd

from backend.config import Settings
from backend.funds import mf_parse, mf_sources, shareholding
from backend.models import ist_now, utcnow
from backend.storage.db import Database

log = logging.getLogger(__name__)
SH_FRESH = timedelta(days=5)        # a stock's shareholding is re-checked after five days
NSE_PAUSE = 0.35                    # seconds between NSE requests
CHANGE_TOLERANCE = 0.005            # quantity changes within 0.5% count as unchanged
INBOX_TYPES = (".xls", ".xlsx", ".xlsm", ".zip", ".htm", ".html", ".csv")


class FundsBusy(RuntimeError):
    pass


class FundsService:
    def __init__(self, db: Database, settings: Settings, symbols: Callable[[], list[dict[str, Any]]] | None = None,
                 nse_session_factory: Callable[[], Any] | None = None,
                 fetch_text: mf_sources.TextFetcher = mf_sources.http_text,
                 fetch_bytes: mf_sources.BytesFetcher = mf_sources.http_bytes,
                 today: Callable[[], date] | None = None, pause: float = NSE_PAUSE,
                 sleep: Callable[[float], None] = time.sleep):
        self.db = db
        self.settings = settings
        self.symbols = symbols or (lambda: [])
        self.nse_session_factory = nse_session_factory
        self.fetch_text = fetch_text
        self.fetch_bytes = fetch_bytes
        self._today = today or (lambda: ist_now().date())
        self.pause = pause
        self.sleep = sleep
        self._sh_lock = threading.Lock()
        self._mf_lock = threading.Lock()
        self.progress: dict[str, dict[str, Any]] = {"shareholding": {}, "mf": {}}
        self.mf_dir = Path(settings.data_dir) / "mf-portfolios"

    # ── shareholding (quarterly, NSE) ────────────────────────
    def start_shareholding(self, force: bool = False) -> bool:
        if not self._sh_lock.acquire(blocking=False):
            return False
        threading.Thread(target=self._sh_locked, args=(force,), daemon=True).start()
        return True

    def refresh_shareholding(self, force: bool = False) -> dict[str, Any]:
        if not self._sh_lock.acquire(blocking=False):
            raise FundsBusy("a shareholding update is already running")
        return self._sh_locked(force)

    def _sh_locked(self, force: bool) -> dict[str, Any]:
        result: dict[str, Any] = {"started_at": utcnow(), "errors": [], "loaded": 0, "checked": 0}
        session = None
        try:
            if self.nse_session_factory is None:
                from backend.ipo.nse import NseSession

                session = NseSession(timeout=15)
            else:
                session = self.nse_session_factory()
            get_json = session.get_json

            def get_text(url: str) -> str:
                r = session.client.get(url, headers={"Accept": "*/*"})
                r.raise_for_status()
                return r.text

            syms = sorted({r["symbol"] for r in self.symbols() if r.get("symbol")})
            fetched = {r[0]: r[1] for r in self.db.fetch_all("SELECT symbol, max(fetched_at) FROM shareholding GROUP BY 1")}
            have: dict[str, set[date]] = {}
            for s, q in self.db.fetch_all("SELECT symbol, quarter_end FROM shareholding"):
                have.setdefault(s, set()).add(q)
            todo = [s for s in syms if force or s not in fetched or utcnow() - fetched[s] > SH_FRESH]
            result["skipped_fresh"] = len(syms) - len(todo)
            for i, sym in enumerate(todo):
                self.progress["shareholding"] = {"done": i, "total": len(todo), "symbol": sym}
                rows, err = shareholding.fetch_symbol(get_json, get_text, sym, have.get(sym, set()))
                result["checked"] += 1
                if err:
                    if len(result["errors"]) < 20:
                        result["errors"].append(err)
                for r in rows:
                    self._save_sh(r)
                    result["loaded"] += 1
                if not rows and not err:  # nothing new: remember that it was checked
                    self.db.execute("UPDATE shareholding SET fetched_at = ? WHERE symbol = ? AND quarter_end = "
                                    "(SELECT max(quarter_end) FROM shareholding WHERE symbol = ?)", [utcnow(), sym, sym])
                self.sleep(self.pause)
            result["status"] = "ok" if result["checked"] and len(result["errors"]) < max(3, result["checked"] // 4) else (
                "ok" if not todo else "partial")
        except Exception as e:  # noqa: BLE001
            log.exception("shareholding update failed")
            result["status"], result["errors"] = "failed", result["errors"] + [str(e)]
        finally:
            if session is not None and hasattr(session, "close"):
                session.close()
            result["finished_at"] = utcnow()
            self.db.set_meta("shareholding_last", result)
            self.progress["shareholding"] = {}
            self._sh_lock.release()
        return result

    def _save_sh(self, r: dict[str, Any]) -> None:
        self.db.execute(
            "INSERT INTO shareholding VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (symbol, quarter_end) DO UPDATE SET "
            "promoter = excluded.promoter, fii = excluded.fii, dii = excluded.dii, mf = excluded.mf, "
            "insurance = excluded.insurance, retail = excluded.retail, public = excluded.public, "
            "pledged = excluded.pledged, fetched_at = excluded.fetched_at",
            [r["symbol"], r["quarter_end"], r.get("promoter"), r.get("fii"), r.get("dii"), r.get("mf"),
             r.get("insurance"), r.get("retail"), r.get("public"), r.get("pledged"), utcnow()])

    def shareholding_history(self, symbol: str, limit: int = 8) -> list[dict[str, Any]]:
        return self.db.fetch_dicts("SELECT * FROM shareholding WHERE symbol = ? ORDER BY quarter_end DESC LIMIT ?",
                                   [symbol.upper(), limit])

    def shareholding_table(self, info: dict[str, dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        """Latest quarter and change vs the previous quarter for every stock with filings."""
        rows = self.db.fetch_dicts("SELECT * FROM shareholding ORDER BY symbol, quarter_end DESC")
        by: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            by.setdefault(r["symbol"], []).append(r)
        out = []
        for sym, hist in by.items():
            c = shareholding.changes(hist)
            extra = (info or {}).get(sym, {})
            out.append({"symbol": sym, "name": extra.get("name"), "cap_category": extra.get("cap_category"),
                        "held": extra.get("held", False), "watchlist": extra.get("watchlist", False), **c})
        return out

    # ── mutual fund portfolios (monthly) ─────────────────────
    def start_mf(self, force: bool = False) -> bool:
        if not self._mf_lock.acquire(blocking=False):
            return False
        threading.Thread(target=self._mf_locked, args=(force,), daemon=True).start()
        return True

    def refresh_mf(self, force: bool = False) -> dict[str, Any]:
        if not self._mf_lock.acquire(blocking=False):
            raise FundsBusy("a fund portfolio update is already running")
        return self._mf_locked(force)

    def _mf_locked(self, force: bool) -> dict[str, Any]:
        result: dict[str, Any] = {"started_at": utcnow(), "sources": {}, "inbox": [], "errors": []}
        try:
            self.progress["mf"] = {"step": "official scheme categories"}
            self._amfi_table(force)
            sources = mf_sources.load_sources(self.settings.config_dir)
            for n, src in enumerate(sources):
                self.progress["mf"] = {"step": f"downloading {src['amc']}", "done": n, "total": len(sources)}
                result["sources"][src["id"]] = self._pull_source(src, force)
            self.progress["mf"] = {"step": "reading the inbox folder"}
            result["inbox"] = self._read_inbox()
            result["status"] = "ok"
        except Exception as e:  # noqa: BLE001
            log.exception("fund portfolio update failed")
            result["status"], result["errors"] = "failed", [str(e)]
        finally:
            result["finished_at"] = utcnow()
            self.db.set_meta("mf_last", result)
            self.progress["mf"] = {}
            self._mf_lock.release()
        return result

    def _amfi_table(self, force: bool = False) -> dict[str, str]:
        meta = self.db.get_meta("amfi_categories")
        if meta and not force and meta.get("date") and date.fromisoformat(meta["date"]) > self._today() - timedelta(days=7):
            return meta.get("table") or {}
        try:
            table = mf_sources.parse_amfi_nav(self.fetch_text(mf_sources.AMFI_NAV))
            if table:
                self.db.set_meta("amfi_categories", {"date": self._today().isoformat(), "table": table})
                return table
        except Exception as e:  # noqa: BLE001 - names still give a category
            log.info("AMFI scheme categories unavailable: %s", e)
        return (meta or {}).get("table") or {}

    def _loaded(self, amc: str, month: date) -> bool:
        return bool(self.db.fetch_all("SELECT 1 FROM mf_files WHERE amc = ? AND month = ? AND status = 'ok'", [amc, month]))

    def _pull_source(self, src: dict[str, Any], force: bool) -> dict[str, Any]:
        out: dict[str, Any] = {"amc": src["amc"], "loaded": [], "failed": [], "already": []}
        months, notes = mf_sources.discover(src, self.fetch_text, self._today())
        out["notes"] = notes
        for month, urls in months:
            if not force and self._loaded(src["amc"], month):
                out["already"].append(month.isoformat())
                continue
            errs = []
            for url in urls:
                try:
                    data = self.fetch_bytes(url)
                except Exception as e:  # noqa: BLE001 - try the next candidate URL
                    errs.append(f"{url.rsplit('/', 1)[-1]}: {e}")
                    continue
                res = self.ingest(data, url.split("?")[0].rsplit("/", 1)[-1], url, amc=src["amc"], month=month)
                (out["loaded"] if res["status"] == "ok" else out["failed"]).append(
                    {"month": month.isoformat(), "schemes": res.get("schemes"), "error": res.get("error")})
                break
            else:
                out["failed"].append({"month": month.isoformat(), "error": "; ".join(errs)[:300] or "no URL"})
        return out

    def _read_inbox(self) -> list[dict[str, Any]]:
        inbox = self.mf_dir / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        out = []
        for p in sorted(inbox.iterdir()):
            if p.is_file() and p.suffix.lower() in INBOX_TYPES:
                res = self.ingest(p.read_bytes(), p.name, f"inbox:{p.name}")
                if res.get("status") != "known":
                    out.append({"file": p.name, **{k: res.get(k) for k in ("status", "amc", "month", "schemes", "error")}})
        return out

    def ingest(self, data: bytes, name: str, source: str, amc: str | None = None, month: date | None = None) -> dict[str, Any]:
        """Read one portfolio file into mf_holdings. The same file (by content) is read once."""
        digest = hashlib.sha1(data).hexdigest()
        known = self.db.fetch_dicts("SELECT status, amc, month, schemes FROM mf_files WHERE file_hash = ?", [digest])
        if known and known[0]["status"] == "ok":
            return {**known[0], "status": "known"}
        try:
            parsed = mf_parse.parse_file(Path(name), data, amc=amc, month=month)
            if not parsed.schemes:
                raise ValueError("no equity holdings found (is this a monthly portfolio file?)")
            if parsed.month is None:
                raise ValueError("the portfolio date couldn't be found; put it in the file name, e.g. Nov-2026")
            table = self._amfi_table()
            isin_map = {r[0]: r[1] for r in self.db.fetch_all("SELECT isin, symbol FROM universe WHERE isin IS NOT NULL")}
            amc_name = parsed.amc or "Unknown fund house"
            rows = 0
            for s in parsed.schemes:
                cat = mf_sources.amfi_category(s.name, table) or s.category
                if cat in ("Debt",):
                    continue
                self.db.execute("DELETE FROM mf_holdings WHERE month = ? AND amc = ? AND scheme = ?", [parsed.month, amc_name, s.name])
                with self.db._lock:
                    self.db._conn.executemany(
                        "INSERT INTO mf_holdings VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        [[parsed.month, amc_name, s.name, cat, r["isin"], isin_map.get(r["isin"]), r["name"][:120],
                          r["quantity"], r["value_cr"], r["pct_nav"]] for r in s.rows])
                rows += len(s.rows)
            res = {"status": "ok", "amc": amc_name, "month": parsed.month, "schemes": len(parsed.schemes), "holdings": rows,
                   "warnings": parsed.warnings}
        except Exception as e:  # noqa: BLE001
            log.info("portfolio file %s not read: %s", name, e)
            res = {"status": "failed", "amc": amc, "month": month, "schemes": 0, "holdings": 0, "error": str(e)[:300]}
        self.db.execute("INSERT INTO mf_files VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (file_hash) DO UPDATE SET "
                        "status = excluded.status, error = excluded.error, loaded_at = excluded.loaded_at, "
                        "amc = excluded.amc, month = excluded.month, schemes = excluded.schemes, holdings = excluded.holdings",
                        [digest, res.get("amc"), res.get("month"), source[:300], utcnow(), res.get("schemes"),
                         res.get("holdings"), res["status"], res.get("error")])
        return res

    # ── analytics ────────────────────────────────────────────
    def months(self) -> list[date]:
        return [r[0] for r in self.db.fetch_all("SELECT DISTINCT month FROM mf_holdings ORDER BY month DESC")]

    def _frame(self, sql: str, params: list[Any]) -> pd.DataFrame:
        return self.db.fetch_df(sql, params)

    def changes(self, category: str | None = None, month: date | None = None, amc: str | None = None,
                scheme: str | None = None) -> tuple[pd.DataFrame, date | None]:
        """Each scheme's holding of each stock in *month* vs that scheme's previous month, with a status:
        new, exit, up, down, same, or 'first' (no earlier month to compare with)."""
        where, params = ["1=1"], []
        if category and category != "All active equity":
            where.append("category = ?")
            params.append(category)
        elif category == "All active equity":
            where.append("category IN (" + ",".join("?" * len(mf_parse.ACTIVE_EQUITY)) + ")")
            params += mf_parse.ACTIVE_EQUITY
        if amc:
            where.append("amc = ?")
            params.append(amc)
        if scheme:
            where.append("scheme = ?")
            params.append(scheme)
        all_rows = self._frame(f"SELECT * FROM mf_holdings WHERE {' AND '.join(where)}", params)
        if all_rows.empty:
            return all_rows, None
        all_rows["month"] = pd.to_datetime(all_rows["month"]).dt.date
        # each scheme's own latest month (fund houses publish on different days), compared with its previous month
        base = all_rows if month is None else all_rows[all_rows["month"] <= month]
        if base.empty:
            return base, None
        cm = base.groupby(["amc", "scheme"])["month"].max().rename("cm").reset_index()
        x = all_rows.merge(cm, on=["amc", "scheme"])
        cur = x[x["month"] == x["cm"]].drop(columns="cm")
        earlier = x[x["month"] < x["cm"]].drop(columns="cm")
        m = max(cm["cm"])
        prev_month = earlier.groupby(["amc", "scheme"])["month"].max().reset_index().rename(columns={"month": "pm"})
        prev = earlier.merge(prev_month, on=["amc", "scheme"])
        prev = prev[prev["month"] == prev["pm"]]
        merged = cur.merge(prev[["amc", "scheme", "isin", "quantity", "value_cr", "pct_nav"]], on=["amc", "scheme", "isin"],
                           how="outer", suffixes=("", "_prev"))
        # rows only in the previous month (exits) need their identity columns filled from that month
        info = prev.set_index(["amc", "scheme", "isin"])
        for col in ("symbol", "name", "category"):
            miss = merged[col].isna()
            if miss.any():
                merged.loc[miss, col] = [info[col].get((a, s_, i)) for a, s_, i in merged.loc[miss, ["amc", "scheme", "isin"]].values]
        cur_month = dict(zip(map(tuple, cm[["amc", "scheme"]].values), cm["cm"]))
        merged["month"] = [cur_month.get((a, s_)) for a, s_ in merged[["amc", "scheme"]].values]
        has_prev = set(map(tuple, prev_month[["amc", "scheme"]].values))
        merged["compared"] = [(a, s) in has_prev for a, s in merged[["amc", "scheme"]].values]
        merged = _adjust_splits(merged)
        merged["status"] = [_status(r) for r in merged.to_dict(orient="records")]
        price = merged["value_cr"] / merged["quantity"]
        price_prev = merged["value_cr_prev"] / merged["quantity_prev"]
        px = price.where(price.notna() & (merged["quantity"] > 0), price_prev)
        dq = merged["quantity"].fillna(0) - merged["quantity_prev"].fillna(0)
        merged["net_buy_cr"] = (dq * px).where(merged["compared"], 0.0)
        return merged, m

    def activity(self, category: str = "All active equity", month: date | None = None) -> dict[str, Any]:
        """Per stock: how many schemes in the category hold it, new entries, exits, increases, decreases and the
        approximate net buying in ₹ crore (quantity change x price) versus each scheme's previous month."""
        df, m = self.changes(category, month)
        if df.empty:
            return {"month": None, "rows": [], "schemes": 0, "compared": 0}
        g = df.groupby("isin")
        out = []
        for isin, x in g:
            cur = x[x["status"] != "exit"]
            new_funds = x[x["status"] == "new"]["scheme"].tolist()
            out.append({
                "isin": isin, "symbol": _first(x["symbol"]), "name": _first(x["name"]),
                "funds": int(len(cur)), "new": int((x["status"] == "new").sum()), "exits": int((x["status"] == "exit").sum()),
                "up": int((x["status"] == "up").sum()), "down": int((x["status"] == "down").sum()),
                "net_buy_cr": round(float(x["net_buy_cr"].sum()), 2),
                "value_cr": round(float(cur["value_cr"].fillna(0).sum()), 2),
                "avg_pct_nav": round(float(cur["pct_nav"].dropna().mean()), 2) if cur["pct_nav"].notna().any() else None,
                "new_funds": new_funds[:6], "exit_funds": x[x["status"] == "exit"]["scheme"].tolist()[:6],
            })
        schemes = df[["amc", "scheme"]].drop_duplicates()
        compared = df[df["compared"]][["amc", "scheme"]].drop_duplicates()
        return {"month": m, "category": category, "rows": out, "schemes": int(len(schemes)), "compared": int(len(compared))}

    def schemes(self) -> list[dict[str, Any]]:
        return self.db.fetch_dicts(
            """
            SELECT amc, scheme, category, max(month) AS month, count(DISTINCT month) AS months,
                   count(*) FILTER (WHERE month = (SELECT max(month) FROM mf_holdings h2 WHERE h2.amc = h.amc AND h2.scheme = h.scheme)) AS holdings
            FROM mf_holdings h GROUP BY amc, scheme, category ORDER BY category, amc, scheme
            """)

    def scheme_detail(self, amc: str, scheme: str) -> dict[str, Any]:
        df, m = self.changes(None, None, amc, scheme)
        if df.empty:
            return {"month": None, "rows": []}
        rows = df.sort_values(["status", "pct_nav"], ascending=[True, False]).astype(object).where(df.notna(), None)
        cols = ["isin", "symbol", "name", "status", "quantity", "quantity_prev", "value_cr", "pct_nav", "pct_nav_prev", "net_buy_cr"]
        return {"month": m, "amc": amc, "scheme": scheme, "category": _first(df["category"]),
                "rows": [{k: r.get(k) for k in cols} for r in rows.to_dict(orient="records")]}

    def overlap(self, a: tuple[str, str], b: tuple[str, str]) -> dict[str, Any]:
        """Common holdings of two schemes (latest month of each); overlap = sum of the smaller weight per stock."""
        def latest(amc: str, scheme: str) -> pd.DataFrame:
            return self._frame("SELECT * FROM mf_holdings WHERE amc = ? AND scheme = ? AND month = "
                               "(SELECT max(month) FROM mf_holdings WHERE amc = ? AND scheme = ?)", [amc, scheme, amc, scheme])
        x, y = latest(*a), latest(*b)
        if x.empty or y.empty:
            return {"overlap_pct": None, "common": [], "a_only": 0, "b_only": 0}
        j = x.merge(y, on="isin", suffixes=("_a", "_b"))
        j["min"] = j[["pct_nav_a", "pct_nav_b"]].min(axis=1)
        common = [{"isin": r["isin"], "symbol": r["symbol_a"] or r["symbol_b"], "name": r["name_a"],
                   "pct_a": r["pct_nav_a"], "pct_b": r["pct_nav_b"]} for r in j.sort_values("min", ascending=False).to_dict(orient="records")]
        return {"overlap_pct": round(float(j["min"].fillna(0).sum()), 2), "common": common,
                "a_only": int(len(x) - len(j)), "b_only": int(len(y) - len(j)), "count_a": int(len(x)), "count_b": int(len(y))}

    def stock_funds(self, symbol: str) -> dict[str, Any]:
        isin = self.db.fetch_all("SELECT isin FROM universe WHERE symbol = ?", [symbol.upper()])
        if not isin or not isin[0][0]:
            hit = self.db.fetch_all("SELECT isin FROM mf_holdings WHERE symbol = ? LIMIT 1", [symbol.upper()])
            isin = hit
        if not isin or not isin[0][0]:
            return {"funds": [], "month": None}
        df, m = self.changes(None, None)
        if df.empty:
            return {"funds": [], "month": None}
        x = df[df["isin"] == isin[0][0]].sort_values("value_cr", ascending=False)
        x = x.astype(object).where(x.notna(), None)
        return {"month": m, "funds": [{k: r.get(k) for k in ("amc", "scheme", "category", "status", "quantity", "quantity_prev",
                                                              "value_cr", "pct_nav")} for r in x.to_dict(orient="records")]}

    def files(self) -> list[dict[str, Any]]:
        return self.db.fetch_dicts("SELECT * FROM mf_files ORDER BY loaded_at DESC LIMIT 60")

    def status(self) -> dict[str, Any]:
        sh = self.db.fetch_all("SELECT count(DISTINCT symbol), max(quarter_end) FROM shareholding")[0]
        mf = self.db.fetch_all("SELECT count(DISTINCT amc || scheme), count(DISTINCT amc), max(month) FROM mf_holdings")[0]
        per_amc = self.db.fetch_dicts("SELECT amc, max(month) AS latest, count(DISTINCT month) AS months, "
                                      "count(DISTINCT scheme) AS schemes FROM mf_holdings GROUP BY amc ORDER BY amc")
        return {
            "shareholding": {"stocks": sh[0], "latest_quarter": sh[1], "running": self._sh_lock.locked(),
                             "progress": self.progress["shareholding"], "last": self.db.get_meta("shareholding_last")},
            "mf": {"schemes": mf[0], "amcs": mf[1], "latest_month": mf[2], "running": self._mf_lock.locked(),
                   "progress": self.progress["mf"], "last": self.db.get_meta("mf_last"), "per_amc": per_amc,
                   "sources": [{"id": s["id"], "amc": s["amc"]} for s in mf_sources.load_sources(self.settings.config_dir)],
                   "inbox": str(self.mf_dir / "inbox"), "categories": self.categories()},
        }

    def categories(self) -> list[dict[str, Any]]:
        return self.db.fetch_dicts("SELECT category, count(DISTINCT amc || scheme) AS schemes FROM mf_holdings "
                                   "GROUP BY category ORDER BY schemes DESC")


def _first(s: pd.Series) -> Any:
    v = s.dropna()
    return v.iloc[0] if len(v) else None


def _status(r: dict[str, Any]) -> str:
    q, p = r.get("quantity"), r.get("quantity_prev")
    has_q = q is not None and not pd.isna(q) and q > 0
    has_p = p is not None and not pd.isna(p) and p > 0
    if not r.get("compared"):
        return "first"
    if has_q and not has_p:
        return "new"
    if has_p and not has_q:
        return "exit"
    if not has_q:
        return "same"
    ratio = q / p
    if ratio > 1 + CHANGE_TOLERANCE:
        return "up"
    if ratio < 1 - CHANGE_TOLERANCE:
        return "down"
    return "same"


def _adjust_splits(df: pd.DataFrame) -> pd.DataFrame:
    """A split or bonus multiplies every fund's quantity by the same ratio: when most schemes holding a stock in
    both months show the same ratio (or a single scheme shows an exact 2x/3x/4x/5x/10x), scale the previous
    quantity so it isn't read as buying."""
    both = df["quantity"].notna() & df["quantity_prev"].notna() & (df["quantity_prev"] > 0) & (df["quantity"] > 0)
    if not both.any():
        return df
    ratios = (df.loc[both, "quantity"] / df.loc[both, "quantity_prev"])
    for isin, r in ratios.groupby(df.loc[both, "isin"]):
        med = float(r.median())
        if abs(med - 1) < 0.05:
            continue
        same = (abs(r / med - 1) < 0.01).mean()
        exact = len(r) == 1 and any(abs(med - k) < 0.01 * k for k in (2, 3, 4, 5, 10))
        if (len(r) >= 2 and same >= 0.7) or exact:
            idx = df.index[(df["isin"] == isin) & df["quantity_prev"].notna()]
            df.loc[idx, "quantity_prev"] = df.loc[idx, "quantity_prev"] * med
    return df
