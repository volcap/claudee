"""IPOs: keep the NSE list fresh, look up GMP, find offer documents, and run the AI analysis on request."""

from __future__ import annotations

import json
import logging
import math
import threading
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable

from backend.config import Settings
from backend.ipo import docs as docs_mod
from backend.ipo import gmp as gmp_mod
from backend.ipo import nse, sebi
from backend.models import ist_now, utcnow
from backend.storage.db import Database

log = logging.getLogger(__name__)
LIST_MAX_AGE = timedelta(minutes=30)
GMP_MAX_AGE = timedelta(hours=3)
GMP_RETRY_EMPTY = timedelta(minutes=30)  # a lookup that found nothing is tried again sooner
KEEP_CLOSED_DAYS = 21          # closed IPOs stay listed for three weeks (listing is T+3 working days)
GMP_AUTO_LIMIT = 20            # automatic GMP lookups per refresh (open + upcoming, mainboard first); more on demand
GMP_WORKERS = 4                # lookups in parallel (each is a web search plus a few page fetches)
RETAIL_MAX, SNII_MAX = 200_000, 1_000_000


class IpoBusy(RuntimeError):
    pass


def add_working_days(d: date, n: int) -> date:
    while n > 0:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d


def timeline(open_d: date | None, close_d: date | None) -> list[dict[str, Any]]:
    """IPO calendar. After the close, dates follow SEBI's T+3 listing timeline (weekends skipped, holidays not)."""
    if not close_d:
        return []
    rows = [("IPO opens", open_d, False), ("IPO closes", close_d, False),
            ("Allotment", add_working_days(close_d, 1), True), ("Refunds", add_working_days(close_d, 2), True),
            ("Shares in demat", add_working_days(close_d, 2), True), ("Listing", add_working_days(close_d, 3), True)]
    return [{"event": e, "date": d.isoformat() if d else None, "expected": exp} for e, d, exp in rows if d]


def lot_table(lot: int | None, price: float | None, board: str) -> list[dict[str, Any]]:
    """Bids by investor category for mainboard IPOs: retail up to ₹2 lakh, small HNI ₹2-10 lakh, big HNI above."""
    if not lot or not price or board != "Mainboard":
        return []
    value = lot * price
    retail_max = max(1, math.floor(RETAIL_MAX / value))
    snii_min, snii_max = retail_max + 1, max(retail_max + 1, math.floor(SNII_MAX / value))
    rows = [("Retail (min)", 1), ("Retail (max)", retail_max), ("Small HNI (min)", snii_min),
            ("Small HNI (max)", snii_max), ("Big HNI (min)", snii_max + 1)]
    return [{"category": c, "lots": n, "shares": n * lot, "amount": round(n * value)} for c, n in rows]


class IpoService:
    def __init__(self, db: Database, settings: Settings, engine: Any = None, ai_configured: bool = False,
                 get_json: nse.JsonFetcher | None = None,
                 sebi_fetch: sebi.TextFetcher = sebi.http_get_text, sebi_post: sebi.SearchPoster | None = sebi.http_post_text,
                 gmp_lookup: Callable[[str, float | None], dict[str, Any]] = gmp_mod.lookup_gmp,
                 download: docs_mod.Downloader = docs_mod.download_pdf,
                 today: Callable[[], date] | None = None):
        self.db = db
        self.settings = settings
        self.engine = engine
        self.ai_configured = ai_configured
        self._get_json = get_json
        self.sebi_fetch = sebi_fetch
        self.sebi_post = sebi_post
        self.gmp_lookup = gmp_lookup
        self.download = download
        self._today = today or (lambda: ist_now().date())
        self._refresh_lock = threading.Lock()
        self._ai_lock = threading.Lock()
        self._gmp_lock = threading.Lock()
        self.gmp_progress: dict[str, Any] = {}
        self.jobs: dict[str, dict[str, Any]] = {}
        self.doc_dir = Path(settings.data_dir) / "ipo-docs"

    # ── list ─────────────────────────────────────────────────
    @property
    def busy(self) -> bool:
        return self._refresh_lock.locked()

    def stale(self) -> bool:
        last = self.db.get_meta("ipo_last_refresh")
        if not last or not last.get("finished_at"):
            return True
        from datetime import datetime

        return utcnow() - datetime.fromisoformat(str(last["finished_at"])) > LIST_MAX_AGE

    def start_refresh(self, with_gmp: bool = True, force_gmp: bool = False) -> bool:
        if not self._refresh_lock.acquire(blocking=False):
            return False
        threading.Thread(target=self._refresh_locked, args=(with_gmp, force_gmp), daemon=True).start()
        return True

    def refresh(self, with_gmp: bool = True, force_gmp: bool = False) -> dict[str, Any]:
        if not self._refresh_lock.acquire(blocking=False):
            raise IpoBusy("an IPO refresh is already running")
        return self._refresh_locked(with_gmp, force_gmp)

    def _refresh_locked(self, with_gmp: bool, force_gmp: bool = False) -> dict[str, Any]:
        result: dict[str, Any] = {"started_at": utcnow(), "errors": []}
        session = None
        try:
            if self._get_json is None:
                session = nse.NseSession()
                get_json = session.get_json
            else:
                get_json = self._get_json
            today = self._today()
            rows, errors = nse.fetch_ipos(get_json, today)
            result["errors"] += errors
            for row in rows:
                existing = self._row(row["ipo_id"])
                need_detail = (existing is None or row["status"] == "open"
                               or not (existing.get("details") or {}).get("detail_loaded"))
                if need_detail:
                    extra = nse.fetch_detail(get_json, row)
                    row["details"] = {**row["details"], **{k: v for k, v in extra.items() if k not in ("subscription", "lot_size")},
                                      "detail_loaded": "detail_error" not in extra}
                    if extra.get("subscription"):
                        row["subscription"] = {**row.get("subscription", {}), **extra["subscription"]}
                    row["lot_size"] = row["lot_size"] or extra.get("lot_size")
                self._upsert(row, existing)
            self._age_out(today, {r["ipo_id"] for r in rows})
            result["ipos"] = len(rows)
            result["status"] = "ok" if not result["errors"] else ("partial" if rows else "failed")
        except Exception as e:  # noqa: BLE001
            log.exception("IPO refresh failed")
            result["status"], result["errors"] = "failed", result["errors"] + [str(e)]
        finally:
            if session is not None:
                session.close()
            result["finished_at"] = utcnow()
            self.db.set_meta("ipo_last_refresh", result)
            self._refresh_lock.release()  # the list is ready: the page stops showing "Updating"
        if with_gmp and result.get("status") != "failed":
            result["gmp"] = self.auto_gmp(force_gmp)
        return result

    def _row(self, ipo_id: str) -> dict[str, Any] | None:
        rows = self.db.fetch_dicts("SELECT * FROM ipos WHERE ipo_id = ?", [ipo_id])
        if not rows:
            return None
        r = rows[0]
        for k in ("subscription", "details"):
            r[k] = json.loads(r[k]) if isinstance(r[k], str) else (r[k] or {})
        return r

    def _upsert(self, row: dict[str, Any], existing: dict[str, Any] | None) -> None:
        now = utcnow()
        details = {**((existing or {}).get("details") or {}), **(row.get("details") or {})}
        old_docs = ((existing or {}).get("details") or {}).get("documents") or []
        new_docs = (row.get("details") or {}).get("documents") or []
        details["documents"] = _merge_docs(old_docs, new_docs)
        sub = row.get("subscription") or (existing or {}).get("subscription") or {}
        self.db.execute(
            """
            INSERT INTO ipos VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (ipo_id) DO UPDATE SET symbol = excluded.symbol, company = excluded.company,
              board = excluded.board, status = excluded.status, open_date = excluded.open_date,
              close_date = excluded.close_date, price_low = excluded.price_low, price_high = excluded.price_high,
              lot_size = excluded.lot_size, issue_size_cr = excluded.issue_size_cr, subscription = excluded.subscription,
              details = excluded.details, updated_at = excluded.updated_at
            """,
            [row["ipo_id"], row.get("symbol"), row["company"], row["board"], row["status"], row.get("open_date"),
             row.get("close_date"), row.get("price_low"), row.get("price_high"),
             row.get("lot_size") or (existing or {}).get("lot_size"), row.get("issue_size_cr"),
             json.dumps(sub), json.dumps(details, default=str), (existing or {}).get("first_seen") or now, now])

    def _age_out(self, today: date, current: set[str]) -> None:
        """IPOs no longer in NSE's open/upcoming lists have closed: mark them so."""
        for r in self.db.fetch_dicts("SELECT ipo_id, close_date, status FROM ipos WHERE status <> 'closed'"):
            if r["ipo_id"] not in current and (r["close_date"] is None or r["close_date"] < today):
                self.db.execute("UPDATE ipos SET status = 'closed', updated_at = ? WHERE ipo_id = ?", [utcnow(), r["ipo_id"]])

    def list(self) -> list[dict[str, Any]]:
        cutoff = self._today() - timedelta(days=KEEP_CLOSED_DAYS)
        rows = self.db.fetch_dicts(
            "SELECT * FROM ipos WHERE status <> 'closed' OR close_date IS NULL OR close_date >= ? ", [cutoff])
        order = {"open": 0, "upcoming": 1, "closed": 2}
        out = []
        for r in rows:
            r["subscription"] = json.loads(r["subscription"]) if isinstance(r["subscription"], str) else (r["subscription"] or {})
            d = json.loads(r["details"]) if isinstance(r["details"], str) else (r["details"] or {})
            r.pop("details", None)
            r["has_documents"] = bool(d.get("documents"))
            r["gmp"] = self.latest_gmp(r["ipo_id"])
            a = self.latest_analysis(r["ipo_id"], full=False)
            r["ai"] = a
            r["min_investment"] = round(r["lot_size"] * r["price_high"]) if r["lot_size"] and r["price_high"] else None
            out.append(r)
        out.sort(key=lambda r: (order.get(r["status"], 3),
                                (r["close_date"] or date.max) if r["status"] == "open" else
                                (r["open_date"] or date.max) if r["status"] == "upcoming" else
                                date.max - (r["close_date"] or date.min)))
        return out

    def detail(self, ipo_id: str) -> dict[str, Any] | None:
        r = self._row(ipo_id)
        if r is None:
            return None
        r["timeline"] = timeline(r["open_date"], r["close_date"])
        r["lot_table"] = lot_table(r["lot_size"], r["price_high"], r["board"])
        r["min_investment"] = round(r["lot_size"] * r["price_high"]) if r["lot_size"] and r["price_high"] else None
        r["gmp"] = self.latest_gmp(ipo_id)
        r["analysis"] = self.latest_analysis(ipo_id, full=True)
        r["jobs"] = {k.split(":", 1)[1]: v for k, v in self.jobs.items() if k.startswith(ipo_id + ":")}
        return r

    # ── GMP ──────────────────────────────────────────────────
    def latest_gmp(self, ipo_id: str) -> dict[str, Any] | None:
        rows = self.db.fetch_dicts("SELECT * FROM ipo_gmp WHERE ipo_id = ? ORDER BY fetched_at DESC LIMIT 1", [ipo_id])
        if not rows:
            return None
        g = rows[0]
        g["sources"] = json.loads(g["sources"]) if isinstance(g["sources"], str) else (g["sources"] or {})
        return g

    def lookup_gmp(self, ipo_id: str) -> dict[str, Any]:
        r = self._row(ipo_id)
        if r is None:
            raise KeyError(ipo_id)
        found = self.gmp_lookup(r["company"], r["price_high"])
        self.db.execute("INSERT INTO ipo_gmp VALUES (?, ?, ?, ?, ?)",
                        [ipo_id, utcnow(), found.get("gmp"), found.get("gmp_pct"), json.dumps(found, default=str)])
        return found

    def auto_gmp(self, force: bool = False) -> dict[str, Any]:
        """GMP for open and upcoming IPOs: figures older than three hours (30 minutes when nothing was found last
        time, or all of them when forced), a few at a time in parallel."""
        if not self._gmp_lock.acquire(blocking=False):
            return {"skipped": "a GMP update is already running"}
        try:
            rows = self.db.fetch_dicts(
                "SELECT ipo_id FROM ipos WHERE status IN ('open', 'upcoming') "
                "ORDER BY board = 'SME', status = 'upcoming', open_date")
            todo = []
            for r in rows:
                g = self.latest_gmp(r["ipo_id"])
                age = GMP_MAX_AGE if g and g.get("gmp") is not None else GMP_RETRY_EMPTY
                if force or not g or utcnow() - g["fetched_at"] >= age:
                    todo.append(r["ipo_id"])
            todo = todo[:GMP_AUTO_LIMIT]
            done = failed = 0
            self.gmp_progress = {"done": 0, "total": len(todo)}
            from concurrent.futures import ThreadPoolExecutor, as_completed

            with ThreadPoolExecutor(max_workers=GMP_WORKERS) as pool:
                futures = {pool.submit(self.lookup_gmp, i): i for i in todo}
                for f in as_completed(futures):
                    try:
                        f.result()
                        done += 1
                    except Exception:  # noqa: BLE001 - GMP is best effort
                        log.exception("GMP lookup failed for %s", futures[f])
                        failed += 1
                    self.gmp_progress = {"done": done + failed, "total": len(todo)}
            return {"looked_up": done, "failed": failed}
        finally:
            self.gmp_progress = {}
            self._gmp_lock.release()

    # ── documents ────────────────────────────────────────────
    def find_documents(self, ipo_id: str) -> dict[str, Any]:
        r = self._row(ipo_id)
        if r is None:
            raise KeyError(ipo_id)
        found, notes = sebi.find_documents(r["company"], self.sebi_fetch, self.sebi_post)
        details = r["details"]
        details["documents"] = _merge_docs(details.get("documents") or [], found)
        details["documents_searched_at"] = utcnow().isoformat()
        self.db.execute("UPDATE ipos SET details = ? WHERE ipo_id = ?", [json.dumps(details, default=str), ipo_id])
        return {"documents": details["documents"], "notes": notes}

    def add_document(self, ipo_id: str, url: str, kind: str = "Document") -> list[dict[str, Any]]:
        r = self._row(ipo_id)
        if r is None:
            raise KeyError(ipo_id)
        details = r["details"]
        details["documents"] = _merge_docs(details.get("documents") or [], [{"kind": kind, "url": url, "title": "Added by you"}])
        self.db.execute("UPDATE ipos SET details = ? WHERE ipo_id = ?", [json.dumps(details, default=str), ipo_id])
        return details["documents"]

    # ── AI analysis ──────────────────────────────────────────
    def latest_analysis(self, ipo_id: str, full: bool) -> dict[str, Any] | None:
        rows = self.db.fetch_dicts("SELECT * FROM ipo_analyses WHERE ipo_id = ? ORDER BY analysis_id DESC LIMIT 1", [ipo_id])
        if not rows:
            return None
        a = rows[0]
        res = json.loads(a["result"]) if isinstance(a["result"], str) else (a["result"] or {})
        if not full:
            v = res.get("verdict") or {}
            return {"verdict": a["verdict"], "confidence": a["confidence"], "analyzed_at": a["analyzed_at"],
                    "listing_view": v.get("listing_view"), "long_term_view": v.get("long_term_view")}
        a["result"] = res
        return a

    def run_job(self, ipo_id: str, kind: str, fn: Callable[[], Any]) -> None:
        key = f"{ipo_id}:{kind}"
        if (self.jobs.get(key) or {}).get("state") == "running":
            raise IpoBusy(f"{kind} is already running for this IPO")
        self.jobs[key] = {"state": "running", "started": utcnow().isoformat()}

        def work() -> None:
            log.info("IPO %s started for %s", kind, ipo_id)
            try:
                out = fn()
                self.jobs[key] = {**self.jobs[key], "state": "done", "result": _small(out)}
                log.info("IPO %s finished for %s: %s", kind, ipo_id, _small(out))
            except Exception as e:  # noqa: BLE001
                log.exception("IPO %s job failed for %s", kind, ipo_id)
                self.jobs[key] = {**self.jobs[key], "state": "failed", "message": str(e)[:400]}

        threading.Thread(target=work, daemon=True).start()

    def choose_document(self, details: dict[str, Any]) -> tuple[str | None, str | None]:
        docs = details.get("documents") or []
        rank = {"RHP": 0, "Prospectus": 0, "DRHP": 1, "Addendum": 3, "Document": 2, "Abridged": 4, "Anchor": 9}
        main = sorted((d for d in docs if d.get("kind") not in ("Abridged", "Anchor", "Addendum")),
                      key=lambda d: rank.get(d.get("kind"), 5))
        abridged = next((d["url"] for d in docs if d.get("kind") == "Abridged"), None)
        return (main[0]["url"] if main else None), abridged

    def analyse(self, ipo_id: str, doc_url: str | None = None, upload: Path | None = None, step: Callable[[str], None] | None = None) -> dict[str, Any]:
        """Find and read the offer document, refresh GMP if stale, run the AI, store the result."""
        say = step or (lambda s: None)
        if not self.ai_configured:
            raise RuntimeError("Set GEMINI_API_KEY (or an Ollama model) in .env to run the AI analysis")
        if self.engine is None or not hasattr(self.engine, "ipo_analyze"):
            raise RuntimeError("The India engine is needed for the AI analysis")
        if not self._ai_lock.acquire(blocking=False):
            raise IpoBusy("another IPO analysis is running; try again in a few minutes")
        try:
            r = self._row(ipo_id)
            if r is None:
                raise KeyError(ipo_id)
            main, abridged = (doc_url, None) if doc_url else self.choose_document(r["details"])
            if upload is None and not main:
                say("finding the RHP/DRHP on SEBI")
                self.find_documents(ipo_id)
                r = self._row(ipo_id)
                main, abridged = self.choose_document(r["details"])
            if upload is None and not main:
                raise ValueError("No RHP or DRHP found on SEBI for this company. Paste the PDF link or upload the PDF.")
            say("downloading and reading the offer document")
            prepared = docs_mod.prepare(main, self.doc_dir, abridged, upload, self.download)
            g = self.latest_gmp(ipo_id)
            if g is None or utcnow() - g["fetched_at"] > GMP_MAX_AGE:
                say("looking up the grey market premium")
                try:
                    self.lookup_gmp(ipo_id)
                    g = self.latest_gmp(ipo_id)
                except Exception:  # noqa: BLE001
                    log.exception("GMP lookup failed")
            market = {
                "company": r["company"], "board": r["board"], "status": r["status"],
                "price_band": [r["price_low"], r["price_high"]], "lot_size": r["lot_size"],
                "min_investment": round(r["lot_size"] * r["price_high"]) if r["lot_size"] and r["price_high"] else None,
                "issue_size_cr": r["issue_size_cr"], "open_date": _iso(r["open_date"]), "close_date": _iso(r["close_date"]),
                "subscription_times": r["subscription"] or None,
                "gmp": None if not g or g.get("gmp") is None else {
                    "gmp_rupees": g["gmp"], "gmp_pct": g["gmp_pct"], "sources": len((g.get("sources") or {}).get("sources", [])),
                    "note": "unofficial grey-market figure from web search"},
            }
            say("AI reading the document and debating (about 1-2 minutes)")
            result = self.engine.ipo_analyze({"company": r["company"], "sections": prepared["sections"],
                                              "labels": docs_mod.LABELS | {"abridged": "Abridged prospectus", "document": "Document"},
                                              "market": market})
            if not result.get("ok"):
                raise RuntimeError(f"AI analysis failed ({result.get('ai_failed')}): {result.get('error')}")
            result["document"] = {"url": prepared.get("url") or main or "uploaded PDF", "abridged": prepared.get("abridged") or abridged,
                                  "pages": prepared["pages"],
                                  "sections": prepared["found"], "chars": prepared["chars"], "notes": prepared["notes"]}
            result["market"] = market
            v = result.get("verdict") or {}
            self.db.execute("INSERT INTO ipo_analyses (ipo_id, analyzed_at, doc_url, verdict, confidence, result) "
                            "VALUES (?, ?, ?, ?, ?, ?)",
                            [ipo_id, utcnow(), main or "upload", v.get("verdict"), v.get("confidence"),
                             json.dumps(result, default=str)])
            return {"verdict": v.get("verdict"), "confidence": v.get("confidence")}
        finally:
            self._ai_lock.release()

    def start_analysis(self, ipo_id: str, doc_url: str | None = None, upload: Path | None = None) -> None:
        key = f"{ipo_id}:ai"

        def step(s: str) -> None:
            self.jobs[key] = {**self.jobs.get(key, {}), "step": s}

        self.run_job(ipo_id, "ai", lambda: self.analyse(ipo_id, doc_url, upload, step))

    def status(self) -> dict[str, Any]:
        return {"last_refresh": self.db.get_meta("ipo_last_refresh"), "refreshing": self.busy,
                "gmp_running": self._gmp_lock.locked(), "gmp_progress": self.gmp_progress,
                "ai_configured": self.ai_configured, "ai_running": self._ai_lock.locked()}


def _iso(d: Any) -> str | None:
    return d.isoformat() if hasattr(d, "isoformat") else d


def _merge_docs(old: list[dict[str, Any]], new: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen, out = set(), []
    for d in list(new) + list(old):
        url = (d or {}).get("url")
        if url and url not in seen:
            seen.add(url)
            out.append(d)
    return out


def _small(out: Any) -> Any:
    if isinstance(out, dict):
        return {k: v for k, v in out.items() if isinstance(v, (str, int, float, bool, type(None)))}
    return None
