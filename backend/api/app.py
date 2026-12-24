"""FastAPI backend. Phase 1: logins, holdings import, price refresh, data quality and the Phase 1 gate.

Run:  python -m backend        (see backend/__main__.py)
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import threading
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from fastapi import Body, Depends, FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from backend.config import Settings, get_settings
from backend.data.fyers_auth import PROVIDER as FYERS, FyersAuth
from backend.data.quality import worst_status
from backend.discover import screener as screener_mod
from backend.discover.service import DiscoverBusy, DiscoverService
from backend.funds.service import FundsService
from backend.ipo.service import IpoBusy, IpoService
from backend.ingest.symbol_master import _register, register_holdings, symbol_for_india
from backend.ingest.tokens import token_status
from backend.ingest.us_csv import SOURCE as US_CSV, parse_us_csv
from backend.data.angel_prices import STATUS_KEY as ANGEL_PRICES
from backend.ingest.angelone import PROVIDER as ANGELONE, AngelOneClient
from backend.market.strip import MarketStrip
from backend.ingest.holdings_csv import broker_label, diff as holdings_diff, export_csv, parse_holdings_csv
from backend.ingest.zerodha import PROVIDER as ZERODHA, ZerodhaClient
from backend.models import IST, QualityResult
from backend.analysis.india_step import IndiaAnalysisStep
from backend.pipeline.gate import evaluate_gate, evaluate_india_gate
from backend.pipeline.refresh import angel_mode, Refresher, RefreshBusy
from backend.storage.db import Database

log = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).with_name("static")


def create_app(settings: Settings | None = None, db: Database | None = None,
               refresher: Refresher | None = None,
               zerodha_factory: Callable[[Settings, Database], ZerodhaClient | None] | None = None,
               fyers_factory: Callable[[Settings, Database], FyersAuth | None] | None = None,
               angelone_factory: Callable[[Settings, Database], AngelOneClient | None] | None = None,
               start_scheduler: bool | None = None,
               india_engine: Any = None, discover: DiscoverService | None = None,
               ipo: IpoService | None = None, funds: FundsService | None = None,
               market: MarketStrip | None = None) -> FastAPI:
    settings = settings or get_settings()
    if not settings.app_password:
        raise RuntimeError("Set APP_PASSWORD in .env before starting the server")
    db = db or Database(settings.db_path)

    def make_zerodha() -> ZerodhaClient | None:
        if zerodha_factory:
            return zerodha_factory(settings, db)
        if not settings.zerodha_configured:
            return None
        return ZerodhaClient(settings.kite_api_key, settings.kite_api_secret, db)

    def make_angelone() -> AngelOneClient | None:
        if angelone_factory:
            return angelone_factory(settings, db)
        if not settings.angel_configured:
            return None
        return AngelOneClient(settings.angel_api_key, settings.angel_client_code, settings.angel_pin, db,
                              totp_secret=settings.angel_totp_secret)

    def make_fyers() -> FyersAuth | None:
        if fyers_factory:
            return fyers_factory(settings, db)
        if not settings.fyers_configured:
            return None
        return FyersAuth(settings.fyers_app_id, settings.fyers_secret_key, settings.fyers_redirect_url, db)

    analysis_cfg = (settings.yaml_config().get("analysis") or {}).get("india") or {}
    if india_engine is None:
        from engines.india_vibe.client import IndiaEngine

        india_engine = IndiaEngine(settings.data_dir, port=settings.india_engine_port, ai_env=settings.ai_env())
    india_step = IndiaAnalysisStep(db, india_engine, analysis_cfg, ai_configured=settings.ai_configured)
    if refresher is None:
        refresher = Refresher(db, settings, zerodha=make_zerodha(), angelone=make_angelone(), post_steps=[india_step])
    elif not refresher.post_steps:
        refresher.post_steps.append(india_step)
    discover = discover or DiscoverService(db, settings)
    ipo = ipo or IpoService(db, settings, india_engine, ai_configured=settings.ai_configured)
    funds = funds or FundsService(db, settings, symbols=discover.universe_rows)
    market = market or MarketStrip.from_config(settings.yaml_config().get("market_strip"))
    run_scheduler = settings.scheduler_enabled if start_scheduler is None else start_scheduler
    jobs: dict[str, dict[str, Any]] = {}  # on-demand stock analyses: symbol_id -> state

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if analysis_cfg.get("enabled", True) and hasattr(india_engine, "start"):
            india_engine.start()
        scheduler = None
        if run_scheduler:
            from backend.scheduler import build_scheduler, catch_up

            schedule_cfg = settings.yaml_config().get("schedule", {})
            scheduler = build_scheduler(refresher, schedule_cfg, discover, ipo, funds)
            scheduler.start()
            log.info("scheduler started: %s", [j.id for j in scheduler.get_jobs()])
            try:
                catch_up(refresher, schedule_cfg)
            except Exception:  # noqa: BLE001 - never block start-up
                log.exception("catch-up check failed")
        yield
        if scheduler:
            scheduler.shutdown(wait=False)
        if hasattr(india_engine, "stop"):
            india_engine.stop()

    app = FastAPI(title="Portfolio bot", version="0.1.0", lifespan=lifespan)
    app.state.db = db
    app.state.refresher = refresher
    app.state.discover = discover
    app.state.ipo = ipo
    app.state.funds = funds
    fyers_states: set[str] = set()

    security = HTTPBasic(realm="portfolio-bot")

    def require_user(credentials: HTTPBasicCredentials = Depends(security)) -> str:
        ok_user = secrets.compare_digest(credentials.username.encode(), settings.app_username.encode())
        ok_pass = secrets.compare_digest(credentials.password.encode(), settings.app_password.encode())
        if not (ok_user and ok_pass):
            raise HTTPException(status_code=401, detail="Wrong username or password",
                                headers={"WWW-Authenticate": 'Basic realm="portfolio-bot"'})
        return credentials.username

    auth = [Depends(require_user)]

    # ── pages ────────────────────────────────────────────────
    @app.get("/api/health")
    def health() -> dict:
        return {"ok": True}

    @app.get("/", dependencies=auth, include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    # ── status ───────────────────────────────────────────────
    @app.get("/api/market", dependencies=auth)
    def market_strip() -> dict:
        """Indices, India VIX, USD/INR and commodities in rupees for the strip under the tabs (cached briefly)."""
        data = market.get()
        return {**data, "refresh_seconds": market.refresh_for(data)}

    @app.get("/api/status", dependencies=auth)
    def status() -> dict:
        return {
            "zerodha": {"configured": settings.zerodha_configured, **token_status(db, ZERODHA)},
            "angelone": {"configured": settings.angel_configured, "auto_login": bool(settings.angel_totp_secret),
                         "prices": db.get_meta(ANGEL_PRICES),
                         "prices_mode": angel_mode(settings.yaml_config().get("prices") or {}),
                         **token_status(db, ANGELONE)},
            "fyers": {"configured": settings.fyers_configured, **token_status(db, FYERS)},
            "refresh_running": refresher.busy,
            "progress": ({**refresher.progress, **india_step.progress} if refresher.busy else
                         ({"step": "analysis", **india_step.progress} if india_step.progress else {})),
            "recent_runs": db.recent_runs(5),
            "history_years": settings.history_years,
        }

    # ── Zerodha login ────────────────────────────────────────
    @app.get("/api/zerodha/login", dependencies=auth)
    def zerodha_login() -> RedirectResponse:
        client = make_zerodha()
        if client is None:
            raise HTTPException(400, "Zerodha is not configured: set KITE_API_KEY and KITE_API_SECRET in .env")
        return RedirectResponse(client.login_url())

    @app.get("/zerodha/callback", dependencies=auth, include_in_schema=False)
    def zerodha_callback(request_token: str | None = None, status: str | None = None) -> RedirectResponse:
        client = make_zerodha()
        if client is None:
            raise HTTPException(400, "Zerodha is not configured")
        if status != "success" or not request_token:
            return RedirectResponse("/?zerodha=cancelled")
        try:
            client.complete_login(request_token)
        except Exception as e:  # noqa: BLE001
            log.warning("Zerodha login failed: %s", e)
            return RedirectResponse("/?zerodha=failed")
        # Pull holdings right away so the page shows them
        try:
            holdings = client.fetch_holdings()
            register_holdings(db, holdings)
            db.replace_positions(ZERODHA, holdings)
        except Exception as e:  # noqa: BLE001
            log.warning("Zerodha holdings fetch after login failed: %s", e)
            return RedirectResponse("/?zerodha=connected-no-holdings")
        return RedirectResponse("/?zerodha=connected")

    # ── Angel One login (holdings only) ──────────────────────
    @app.post("/api/angelone/login", dependencies=auth)
    def angelone_login(body: dict | None = Body(None)) -> dict:
        client = make_angelone()
        if client is None:
            raise HTTPException(400, "Angel One is not configured: set ANGEL_API_KEY, ANGEL_CLIENT_CODE and ANGEL_PIN in .env")
        code = str((body or {}).get("code") or "").strip() or None
        try:
            client.login(code)
        except (PermissionError, ValueError) as e:
            raise HTTPException(400, str(e))
        except Exception as e:  # noqa: BLE001 - network trouble
            log.warning("Angel One login failed: %s", e)
            raise HTTPException(502, f"Could not reach Angel One: {e}")
        try:
            holdings = client.fetch_holdings()
            register_holdings(db, holdings)
            db.replace_positions(ANGELONE, holdings)
        except Exception as e:  # noqa: BLE001
            log.warning("Angel One holdings fetch after login failed: %s", e)
            return {"ok": True, "holdings": None, "note": f"Logged in, but holdings could not be read: {e}"}
        return {"ok": True, "holdings": len(holdings)}

    @app.post("/api/angelone/logout", dependencies=auth)
    def angelone_logout() -> dict:
        """Forget the stored session (holdings stay as last loaded)."""
        db.delete_token(ANGELONE)
        return {"ok": True}

    # ── Fyers login ──────────────────────────────────────────
    @app.get("/api/fyers/login", dependencies=auth)
    def fyers_login() -> RedirectResponse:
        client = make_fyers()
        if client is None:
            raise HTTPException(400, "Fyers is not configured: set FYERS_APP_ID and FYERS_SECRET_KEY in .env")
        state = secrets.token_urlsafe(16)
        fyers_states.add(state)
        return RedirectResponse(client.login_url(state))

    @app.get("/fyers/callback", dependencies=auth, include_in_schema=False)
    def fyers_callback(auth_code: str | None = None, state: str | None = None, s: str | None = None) -> RedirectResponse:
        client = make_fyers()
        if client is None:
            raise HTTPException(400, "Fyers is not configured")
        if not state or state not in fyers_states:
            return RedirectResponse("/?fyers=bad-state")
        fyers_states.discard(state)
        if not auth_code or (s and s != "ok"):
            return RedirectResponse("/?fyers=cancelled")
        try:
            client.complete_login(auth_code)
        except Exception as e:  # noqa: BLE001
            log.warning("Fyers login failed: %s", e)
            return RedirectResponse("/?fyers=failed")
        return RedirectResponse("/?fyers=connected")

    # ── US positions ─────────────────────────────────────────
    @app.post("/api/us-positions", dependencies=auth)
    async def upload_us_positions(file: UploadFile = File(...)) -> dict:
        content = await file.read()
        result = parse_us_csv(content)
        if result.errors:
            raise HTTPException(422, {"message": "The CSV has problems; nothing was saved.", "errors": result.errors})
        register_holdings(db, result.holdings)
        db.replace_positions(US_CSV, result.holdings)
        return {"saved": len(result.holdings), "symbols": [h.symbol for h in result.holdings]}

    # ── holdings CSV: download from every broker, upload to restore ──
    @app.post("/api/holdings/sync", dependencies=auth)
    def holdings_sync() -> dict:
        """Fetch holdings from every broker that can be reached now, so a download is current."""
        notes = refresher.sync_holdings()
        brokers: dict[str, dict] = {}
        for r in db.positions_by_source():
            b = brokers.setdefault(r["source"], {"broker": broker_label(r["source"]), "rows": 0, "as_of": None})
            b["rows"] += 1
            if r["updated_at"] and (b["as_of"] is None or r["updated_at"] > b["as_of"]):
                b["as_of"] = r["updated_at"]
        return {"notes": notes, "brokers": list(brokers.values())}

    @app.get("/api/holdings/export.csv", dependencies=auth)
    def holdings_export() -> Response:
        rows = db.positions_by_source()
        if not rows:
            raise HTTPException(404, "No holdings to export yet: log in to a broker first")
        analyses = {a["symbol_id"]: a for a in db.latest_analyses()}
        body = export_csv(rows, db.latest_closes(), analyses)
        name = f"holdings-{datetime.now(IST).strftime('%Y-%m-%d')}.csv"
        return Response(body, media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})

    @app.post("/api/holdings/import", dependencies=auth)
    async def holdings_import(file: UploadFile = File(...), apply: bool = Query(False)) -> dict:
        """Check a holdings CSV (apply=false: preview only) or save it (apply=true). Each broker named in the file
        has its holdings replaced by the file's rows; brokers not in the file are left alone."""
        result = parse_holdings_csv(await file.read())
        if result.errors:
            raise HTTPException(422, {"message": "The CSV has problems; nothing was saved.", "errors": result.errors[:50],
                                      "more": max(0, len(result.errors) - 50)})
        current: dict[str, list[dict]] = defaultdict(list)
        for r in db.positions_by_source():
            current[r["source"]].append(r)
        brokers = [{"source": src, "broker": broker_label(src), **holdings_diff(current.get(src, []), hs)}
                   for src, hs in sorted(result.holdings.items())]
        untouched = sorted(broker_label(s) for s in current if s not in result.holdings)
        if apply:
            for src, hs in result.holdings.items():
                register_holdings(db, hs)
                db.replace_positions(src, hs)
        return {"applied": apply, "brokers": brokers, "untouched": untouched, "notes": result.notes}

    # ── holdings ─────────────────────────────────────────────
    @app.get("/api/holdings", dependencies=auth)
    def holdings() -> dict:
        quality: dict[str, list[QualityResult]] = defaultdict(list)
        for q in db.latest_quality():
            quality[q["symbol_id"]].append(QualityResult(q["check_name"], q["status"], q["detail"] or ""))
        out = []
        for p in db.current_positions():
            sid = p["symbol_id"]
            first, last, count = db.price_range(sid)
            last_close = None
            if count:
                row = db.fetch_all("SELECT close, source FROM prices_daily WHERE symbol_id = ? ORDER BY date DESC LIMIT 1", [sid])
                last_close, source = row[0]
            else:
                source = None
            q = quality.get(sid, [])
            out.append({
                **{k: p[k] for k in ("symbol_id", "market", "symbol", "name", "sector", "source", "quantity", "avg_cost", "currency")},
                "by_source": p.get("by_source") or [],
                "last_close": last_close, "price_source": source, "bars": count,
                "first_date": str(first) if first else None, "last_date": str(last) if last else None,
                "quality": worst_status(q) if q else None,
                "quality_issues": [f"{r.check}: {r.detail}" for r in q if r.status != "pass"],
            })
        return {"holdings": out}

    # ── refresh ──────────────────────────────────────────────
    @app.post("/api/refresh", dependencies=auth)
    def refresh(market: str = Query("ALL", pattern="^(IN|US|ALL)$"), ai: bool = Query(True)) -> dict:
        try:
            run_id = refresher.start(market)
        except RefreshBusy:
            raise HTTPException(409, "A refresh is already running")
        threading.Thread(target=_safe_run, args=(refresher, run_id, market, ai), daemon=True).start()
        return {"run_id": run_id, "market": market, "ai": ai}

    @app.get("/api/runs/{run_id}", dependencies=auth)
    def run_detail(run_id: int) -> dict:
        run = db.get_run(run_id)
        if run is None:
            raise HTTPException(404, "No such run")
        return run

    # ── prices, quality, gate ────────────────────────────────
    @app.get("/api/prices/{symbol_id}", dependencies=auth)
    def prices(symbol_id: str, days: int = Query(400, ge=1, le=4000)) -> dict:
        df = db.get_prices(symbol_id.upper(), start=date.today() - timedelta(days=days))
        if df.empty:
            raise HTTPException(404, "No prices stored for this symbol")
        df = df.astype({"date": str})
        return {"symbol_id": symbol_id.upper(), "bars": df.to_dict(orient="records")}

    @app.get("/api/quality", dependencies=auth)
    def quality() -> dict:
        return {"checks": db.latest_quality()}

    @app.get("/api/gate", dependencies=auth)
    def gate() -> dict:
        return evaluate_gate(db)

    # ── engines and analysis (Phase 2) ───────────────────────
    @app.get("/api/engines", dependencies=auth)
    def engines() -> dict:
        return {"india": india_engine.status(), "ai_configured": settings.ai_configured,
                "ai_provider": settings.ai_provider, "ai_model": settings.ai_model,
                "analysis_running": india_step.busy}

    @app.get("/api/analysis", dependencies=auth)
    def analysis_list() -> dict:
        return {"analyses": db.latest_analyses()}

    @app.get("/api/analysis/{symbol_id}", dependencies=auth)
    def analysis_detail(symbol_id: str) -> dict:
        sid = symbol_id.upper()
        latest = db.latest_analysis(sid)
        if latest is None:
            raise HTTPException(404, "No analysis yet for this stock")
        last_deep = latest if latest.get("deep") else db.latest_analysis(sid, deep_only=True)
        return {"latest": latest, "last_deep": last_deep, "history": db.analysis_history(sid)}

    @app.post("/api/analysis/{symbol_id}/deep", dependencies=auth)
    def analysis_deep(symbol_id: str) -> dict:
        sid = symbol_id.upper()
        if not sid.startswith("IN:"):
            raise HTTPException(400, "Deep analysis is available for Indian stocks in Phase 2")
        if db.get_symbol(sid) is None:
            raise HTTPException(404, "Unknown stock")
        if not settings.ai_configured:
            raise HTTPException(400, "Set GEMINI_API_KEY (or an Ollama model) in .env to run the AI debate")
        if india_step.busy or refresher.busy:
            raise HTTPException(409, "An analysis or refresh is already running")
        threading.Thread(target=_safe_deep, args=(india_step, sid), daemon=True).start()
        return {"started": True, "symbol_id": sid}

    @app.get("/api/gate2", dependencies=auth)
    def gate2() -> dict:
        return evaluate_india_gate(db, india_engine.status())

    # ── discover: search, watchlist, screener (Phase 6) ──────
    def _ensure_symbol(symbol: str) -> str:
        sym = symbol.strip().upper().removeprefix("IN:")
        if not sym or not sym.replace("-", "").replace("&", "").isalnum() or len(sym) > 20:
            raise HTTPException(400, "Enter an NSE symbol such as INFY")
        sid = f"IN:{sym}"
        if db.get_symbol(sid) is None:
            u = db.universe_row(sym) or {}
            _register(db, symbol_for_india(sym, isin=u.get("isin"), name=u.get("name")))
        return sid

    def _summary(sid: str) -> dict[str, Any]:
        info = db.get_symbol(sid)
        a = db.latest_analysis(sid)
        return {"symbol_id": sid, "symbol": sid.split(":", 1)[1], "name": info.name if info else None,
                "sector": info.sector if info else None, "held": sid in discover.held_ids(),
                "watchlist": sid in discover.watched_ids(), "job": jobs.get(sid),
                "analysis": None if a is None else {k: a.get(k) for k in (
                    "analysis_id", "analyzed_at", "deep", "views", "technical", "fundamental", "news",
                    "scorecard_verdict", "engine_verdict", "engine_confidence")}}

    @app.get("/api/search", dependencies=auth)
    def search(q: str = Query(..., min_length=1, max_length=60)) -> dict:
        return {"results": discover.search(q)}

    @app.get("/api/watchlist", dependencies=auth)
    def watchlist() -> dict:
        rows = []
        for sid in sorted(discover.watched_ids()):
            row = _summary(sid)
            last = db.fetch_all("SELECT close FROM prices_daily WHERE symbol_id = ? ORDER BY date DESC LIMIT 1", [sid])
            row["last_close"] = last[0][0] if last else None
            rows.append(row)
        return {"watchlist": rows}

    @app.post("/api/watchlist", dependencies=auth)
    def watch_add(body: dict = Body(...)) -> dict:
        sid = _ensure_symbol(str(body.get("symbol", "")))
        db.add_watch(sid, body.get("note"))
        return _summary(sid)

    @app.delete("/api/watchlist/{symbol_id}", dependencies=auth)
    def watch_remove(symbol_id: str) -> dict:
        sid = symbol_id.upper()
        if not db.remove_watch(sid):
            raise HTTPException(404, "Not on the page watchlist (stocks in config/watchlist.yaml are removed there)")
        return {"removed": sid}

    @app.get("/api/stocks/{symbol}", dependencies=auth)
    def stock(symbol: str) -> dict:
        sid = f"IN:{symbol.upper().removeprefix('IN:')}"
        out = _summary(sid)
        out["screener"] = discover.stock_row(sid.split(":", 1)[1])
        out["universe"] = db.universe_row(sid.split(":", 1)[1])
        return out

    @app.post("/api/stocks/{symbol}/analyse", dependencies=auth)
    def stock_analyse(symbol: str, deep: bool = Query(False)) -> dict:
        sid = _ensure_symbol(symbol)
        if deep and not settings.ai_configured:
            raise HTTPException(400, "Set GEMINI_API_KEY (or an Ollama model) in .env to run the AI debate")
        if india_step.busy or refresher.busy or (jobs.get(sid) or {}).get("state") == "running":
            raise HTTPException(409, "An analysis or refresh is already running; try again in a minute")
        jobs[sid] = {"state": "running", "step": "loading prices", "deep": deep}
        threading.Thread(target=_analyse_job, args=(refresher, india_step, jobs, sid, deep), daemon=True).start()
        return _summary(sid)

    @app.get("/api/discover/status", dependencies=auth)
    def discover_status() -> dict:
        return discover.status()

    @app.post("/api/discover/refresh", dependencies=auth)
    def discover_refresh(kind: str = Query("all", pattern="^(all|prices)$"), force: bool = Query(False)) -> dict:
        try:
            discover.start(kind, force)
        except DiscoverBusy:
            raise HTTPException(409, "A screener update is already running")
        return {"started": True, "kind": kind}

    @app.get("/api/discover/fields", dependencies=auth)
    def discover_fields() -> dict:
        return {"fields": screener_mod.fields_meta(), "presets": screener_mod.PRESETS, "ops": list(screener_mod.OPS)}

    @app.post("/api/discover/screen", dependencies=auth)
    def discover_screen(body: dict = Body(...)) -> dict:
        try:
            return discover.screen(body.get("conditions") or [], body.get("sort") or "quick_score",
                                   bool(body.get("ascending", False)), min(int(body.get("limit") or 100), 500))
        except (ValueError, TypeError) as e:
            raise HTTPException(400, f"Bad filter: {e}")

    # ── IPOs (Phase 7) ───────────────────────────────────────
    def _ipo_or_404(ipo_id: str) -> dict[str, Any]:
        d = ipo.detail(ipo_id.upper())
        if d is None:
            raise HTTPException(404, "Unknown IPO")
        return d

    @app.get("/api/ipos", dependencies=auth)
    def ipos() -> dict:
        if ipo.stale() and not ipo.busy:
            ipo.start_refresh()
        status = ipo.status()  # read before the list: "not refreshing" then guarantees the list is complete
        return {**status, "ipos": ipo.list()}

    @app.post("/api/ipos/refresh", dependencies=auth)
    def ipos_refresh() -> dict:
        if not ipo.start_refresh(force_gmp=True):  # the button re-checks every GMP
            raise HTTPException(409, "An IPO refresh is already running")
        return {"started": True}

    @app.get("/api/ipos/{ipo_id}", dependencies=auth)
    def ipo_detail(ipo_id: str) -> dict:
        return _ipo_or_404(ipo_id)

    @app.post("/api/ipos/{ipo_id}/gmp", dependencies=auth)
    def ipo_gmp(ipo_id: str) -> dict:
        d = _ipo_or_404(ipo_id)
        try:
            ipo.run_job(d["ipo_id"], "gmp", lambda: ipo.lookup_gmp(d["ipo_id"]))
        except IpoBusy as e:
            raise HTTPException(409, str(e))
        return {"started": True}

    @app.post("/api/ipos/{ipo_id}/documents/find", dependencies=auth)
    def ipo_find_docs(ipo_id: str) -> dict:
        d = _ipo_or_404(ipo_id)
        try:
            ipo.run_job(d["ipo_id"], "docs", lambda: ipo.find_documents(d["ipo_id"]))
        except IpoBusy as e:
            raise HTTPException(409, str(e))
        return {"started": True}

    @app.post("/api/ipos/{ipo_id}/documents", dependencies=auth)
    def ipo_add_doc(ipo_id: str, body: dict = Body(...)) -> dict:
        d = _ipo_or_404(ipo_id)
        url = str(body.get("url", "")).strip()
        if not url.lower().startswith(("http://", "https://")):
            raise HTTPException(400, "Paste a full http(s) link to the PDF")
        return {"documents": ipo.add_document(d["ipo_id"], url, str(body.get("kind") or "Document"))}

    @app.post("/api/ipos/{ipo_id}/analyse", dependencies=auth)
    def ipo_analyse(ipo_id: str, body: dict | None = Body(None)) -> dict:
        d = _ipo_or_404(ipo_id)
        if not settings.ai_configured:
            raise HTTPException(400, "Set GEMINI_API_KEY (or an Ollama model) in .env to run the AI analysis")
        url = str((body or {}).get("url") or "").strip() or None
        try:
            ipo.start_analysis(d["ipo_id"], url)
        except IpoBusy as e:
            raise HTTPException(409, str(e))
        return {"started": True}

    @app.post("/api/ipos/{ipo_id}/upload", dependencies=auth)
    async def ipo_upload(ipo_id: str, file: UploadFile = File(...)) -> dict:
        d = _ipo_or_404(ipo_id)
        if not settings.ai_configured:
            raise HTTPException(400, "Set GEMINI_API_KEY (or an Ollama model) in .env to run the AI analysis")
        content = await file.read(150 * 1024 * 1024 + 1)
        if len(content) > 150 * 1024 * 1024:
            raise HTTPException(413, "The PDF is larger than 150 MB")
        if not content.startswith(b"%PDF-"):
            raise HTTPException(400, "That file is not a PDF")
        path = ipo.doc_dir / f"upload-{d['ipo_id']}.pdf"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        try:
            ipo.start_analysis(d["ipo_id"], None, path)
        except IpoBusy as e:
            raise HTTPException(409, str(e))
        return {"started": True, "bytes": len(content)}

    # ── Funds & FII (Phase 8) ────────────────────────────────
    def _stock_info() -> dict[str, dict[str, Any]]:
        try:
            df = discover.frame()
        except Exception:  # noqa: BLE001 - names and sizes are a nicety
            return {}
        if df.empty:
            return {}
        cols = [c for c in ("symbol", "name", "cap_category", "held", "watchlist") if c in df]
        return {r["symbol"]: r for r in df[cols].astype(object).where(df[cols].notna(), None).to_dict(orient="records")}

    @app.get("/api/funds/status", dependencies=auth)
    def funds_status() -> dict:
        return funds.status()

    @app.post("/api/funds/shareholding/refresh", dependencies=auth)
    def funds_sh_refresh(force: bool = Query(False)) -> dict:
        if not funds.start_shareholding(force):
            raise HTTPException(409, "A shareholding update is already running")
        return {"started": True}

    @app.get("/api/funds/shareholding", dependencies=auth)
    def funds_sh() -> dict:
        return {"rows": funds.shareholding_table(_stock_info())}

    @app.post("/api/funds/mf/refresh", dependencies=auth)
    def funds_mf_refresh(force: bool = Query(False)) -> dict:
        if not funds.start_mf(force):
            raise HTTPException(409, "A fund portfolio update is already running")
        return {"started": True}

    @app.post("/api/funds/mf/upload", dependencies=auth)
    async def funds_mf_upload(files: list[UploadFile] = File(...)) -> dict:
        results = []
        for f in files[:40]:
            name = Path(f.filename or "upload").name
            data = await f.read(150 * 1024 * 1024 + 1)
            if len(data) > 150 * 1024 * 1024:
                results.append({"file": name, "status": "failed", "error": "larger than 150 MB"})
                continue
            if not name.lower().endswith((".xls", ".xlsx", ".xlsm", ".zip", ".htm", ".html", ".csv")):
                results.append({"file": name, "status": "failed", "error": "not a spreadsheet, zip or HTML file"})
                continue
            res = await asyncio.to_thread(funds.ingest, data, name, f"upload:{name}")
            results.append({"file": name, **{k: res.get(k) for k in ("status", "amc", "month", "schemes", "holdings", "error")}})
        return {"results": results}

    @app.get("/api/funds/mf/activity", dependencies=auth)
    def funds_mf_activity(category: str = Query("All active equity"), month: str | None = Query(None)) -> dict:
        try:
            m = date.fromisoformat(month) if month else None
        except ValueError:
            raise HTTPException(400, "month must be YYYY-MM-DD")
        out = funds.activity(category, m)
        info = _stock_info()
        for r in out["rows"]:
            extra = info.get(r["symbol"] or "", {})
            r.update({"cap_category": extra.get("cap_category"), "held": bool(extra.get("held")),
                      "watchlist": bool(extra.get("watchlist"))})
        out["months"] = funds.months()[:12]
        return out

    @app.get("/api/funds/mf/schemes", dependencies=auth)
    def funds_mf_schemes() -> dict:
        return {"schemes": funds.schemes()}

    @app.get("/api/funds/mf/scheme", dependencies=auth)
    def funds_mf_scheme(amc: str = Query(...), scheme: str = Query(...)) -> dict:
        return funds.scheme_detail(amc, scheme)

    @app.get("/api/funds/mf/overlap", dependencies=auth)
    def funds_mf_overlap(a_amc: str = Query(...), a: str = Query(...), b_amc: str = Query(...), b: str = Query(...)) -> dict:
        return funds.overlap((a_amc, a), (b_amc, b))

    @app.get("/api/funds/mf/files", dependencies=auth)
    def funds_mf_files() -> dict:
        return {"files": funds.files()}

    @app.get("/api/funds/stock/{symbol}", dependencies=auth)
    def funds_stock(symbol: str) -> dict:
        sym = symbol.upper().removeprefix("IN:")
        return {**funds.stock_funds(sym), "shareholding": funds.shareholding_history(sym)}

    return app


def _analyse_job(refresher: Refresher, step: IndiaAnalysisStep, jobs: dict, sid: str, deep: bool) -> None:
    """Load prices for a stock picked on the page, then run the India engine on it."""
    try:
        loaded = refresher.load_one(sid)
        jobs[sid] = {**jobs[sid], "prices": loaded}
        if not loaded["source"]:
            jobs[sid] = {**jobs[sid], "state": "failed",
                         "message": "No prices: " + ("; ".join(loaded["errors"]) or "no source had data")}
            return
        if loaded["quality"] == "fail":
            jobs[sid] = {**jobs[sid], "state": "failed",
                         "message": "Price data failed the quality checks: " + "; ".join(loaded["quality_issues"][:3])}
            return
        jobs[sid] = {**jobs[sid], "step": "AI debate (1-2 min)" if deep else "analysing"}
        stored = step.analyse_now(sid, deep=deep)
        if stored is None:
            jobs[sid] = {**jobs[sid], "state": "failed", "message": "The engine returned no result"}
        else:
            note = next((n for n in stored.get("notes", []) if n.startswith("AI debate failed")), None)
            jobs[sid] = {**jobs[sid], "state": "done", "analysis_id": stored["analysis_id"], "message": note}
    except Exception as e:  # noqa: BLE001
        log.exception("on-demand analysis of %s failed", sid)
        jobs[sid] = {**jobs.get(sid, {}), "state": "failed", "message": str(e)}


def _safe_deep(step: IndiaAnalysisStep, symbol_id: str) -> None:
    try:
        step.analyse_now(symbol_id, deep=True)
    except Exception:  # noqa: BLE001
        log.exception("deep analysis of %s failed", symbol_id)


def _safe_run(refresher: Refresher, run_id: int, market: str, ai: bool = True) -> None:
    try:
        refresher.run_started(run_id, market, ai)
    except Exception:  # noqa: BLE001 - the run record already holds the error
        log.exception("refresh run %s failed", run_id)


