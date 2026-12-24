"""India equity analysis service: india-trade-cli's analysts, scorecard, bull/bear debate, synthesis and trade
plans, restricted to cash equities.

Runs inside india-trade-cli's own Python environment (vendor/.venv-india) as a separate local process, so its
dependencies never mix with ours. Started and stopped by the backend (engines/india_vibe/launcher.py).

What is switched off, and how:
  * F&O: the Options analyst is never run; options tools (PCR, max pain, IV, Greeks, chains, GEX, OI, options
    scanners and backtests) are not in the tool registry; F&O lot sizes are cleared so the trade planner can only
    choose equity strategies; any plan that still names an F&O leg is dropped.
  * Orders: no broker is ever logged in inside this process (logins are blocked), broker account tools are not
    in the registry, and this service exposes no endpoint except /health and /analyze.

Improvements over running india-trade-cli as-is:
  * Scoring: the Fundamental score is rescaled to the same -100..+100 scale as the others, and analysts whose
    data failed to load are left out instead of voting (see corrected_reports).
  * Prices come from our quality-checked store (sent with each request), not a fresh Yahoo download.
  * The Sector Rotation analyst knows every holding's sector (theirs covers ~35 large caps) and also sees the
    Bank and Financial Services indices.
  * The Risk analyst sees your real holdings and portfolio value instead of a default capital figure.

Only stdlib, pandas, fastapi/uvicorn and india-trade-cli are imported here.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

import warnings  # noqa: E402

warnings.filterwarnings("ignore", category=DeprecationWarning)  # yfinance's fast_info notice filled the engine log

# ── environment, before any india-trade-cli import ───────────
# india-trade-cli prints emoji and symbols to the console. On Windows a redirected stdout uses the ANSI code
# page, so one print would raise UnicodeEncodeError in the middle of an analysis; write UTF-8 and never fail.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError, OSError):
        pass
ENGINE_DIR = Path(os.environ.get("INDIA_ENGINE_DIR", Path(__file__).resolve().parents[2] / "vendor" / "india-trade-cli"))
if str(ENGINE_DIR) not in sys.path:
    sys.path.insert(0, str(ENGINE_DIR))
os.environ.setdefault("TRADING_PLATFORM_HOME", str(Path(__file__).resolve().parents[2] / "data" / "india-engine"))
os.environ["_CLI_BATCH_MODE"] = "1"          # never prompt for credentials
os.environ["TRADING_MODE"] = "PAPER"          # belt and braces: their paper mode
os.environ.setdefault("AI_PROVIDER", "gemini")
# Free tier (Dec 2026): 3.5 Flash-Lite allows about 10 calls a minute and 500 a day. Google retired 2.5 Flash for
# new keys; the Flash models (3.6 / 3.8) allow only 20 calls a day, too few for a debate per stock.
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
if os.environ["AI_PROVIDER"] == "gemini":
    os.environ.setdefault("AI_MODEL", DEFAULT_GEMINI_MODEL)

import pandas as pd  # noqa: E402

# Analysts used. The Options analyst is deliberately absent.
EQUITY_ANALYSTS = ("Technical", "Fundamental", "News & Macro", "Sentiment", "Sector Rotation", "Risk Manager")

# Read-only tools the equity analysts and the debate/synthesis LLM may use.
ALLOWED_TOOLS = (
    "technical_analyse", "fundamental_analyse", "score_fundamentals", "signal_ensemble", "compute_dcf",
    "get_quote", "get_market_snapshot", "get_gift_nifty", "get_vix", "get_sector_snapshot",
    "get_market_news", "get_stock_news", "get_upcoming_events", "get_fii_dii_data", "get_market_breadth",
    "get_sentiment", "get_earnings_calendar", "get_flow_intelligence", "get_shareholding_pattern",
    "get_bulk_block_deals", "get_most_active_stocks", "web_search",
)
FNO_WORDS = (" CE", " PE", " FUT", "NFO", "NRML", "OPTION", "STRADDLE", "STRANGLE", "SPREAD", "IRON CONDOR")


# ── lock-down ────────────────────────────────────────────────
def _blocked(*_a: Any, **_k: Any) -> Any:
    raise PermissionError("Broker logins are disabled in the portfolio-bot India engine (analysis only)")


def lock_down() -> dict[str, Any]:
    """Make broker logins impossible and F&O lot sizes empty in this process. Returns a status dict."""
    import brokers.session as session
    from engine import trader

    for name in ("register_broker", "login", "connect_broker", "_do_auth", "_make_broker", "_recreate_broker_from_token"):
        if hasattr(session, name):
            setattr(session, name, _blocked)
    session._brokers.clear()
    trader.LOT_SIZES.clear()
    import agent.core as core

    core.MAX_TOOL_ROUNDS = int(os.environ.get("AI_MAX_TOOL_ROUNDS", "3"))
    return {"brokers": len(session.get_all_brokers()), "fno_lot_sizes": len(trader.LOT_SIZES)}


# ── price injection ──────────────────────────────────────────
_PRICE_OVERRIDE: dict[str, pd.DataFrame] = {}
_original_get_ohlcv: Callable[..., pd.DataFrame] | None = None


def _patched_get_ohlcv(symbol: str, exchange: str = "NSE", interval: str = "day", from_date=None, to_date=None,
                       days: int = 365) -> pd.DataFrame:
    df = _PRICE_OVERRIDE.get(str(symbol).upper())
    if df is not None and interval in ("day", "1d", "D"):
        end = pd.Timestamp(to_date) if to_date is not None else df.index.max()
        start = pd.Timestamp(from_date) if from_date is not None else end - pd.Timedelta(days=days)
        return df[(df.index >= start) & (df.index <= end)].copy()
    assert _original_get_ohlcv is not None
    return _original_get_ohlcv(symbol=symbol, exchange=exchange, interval=interval, from_date=from_date,
                               to_date=to_date, days=days)


def install_price_injection() -> None:
    """Route daily-candle requests for symbols we supplied to our stored prices; everything else falls through."""
    global _original_get_ohlcv
    import analysis.technical as technical
    import market.history as history

    if _original_get_ohlcv is None:
        _original_get_ohlcv = history.get_ohlcv
    history.get_ohlcv = _patched_get_ohlcv
    technical.get_ohlcv = _patched_get_ohlcv


def bars_to_frame(bars: list[dict[str, Any]]) -> pd.DataFrame:
    df = pd.DataFrame(bars)
    if df.empty:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    df["date"] = pd.to_datetime(df["date"])
    df = df.set_index("date").sort_index()
    return df[["open", "high", "low", "close", "volume"]].astype(float)


# ── sectors ──────────────────────────────────────────────────
def sector_key(sector: str | None, industry: str | None) -> str | None:
    """Map a Yahoo sector/industry to india-trade-cli's sector index keys."""
    s, i = (sector or "").lower(), (industry or "").lower()
    if "bank" in i:
        return "BANK"
    if s == "financial services" or any(w in i for w in ("insurance", "credit", "capital markets", "asset management")):
        return "FINANCE"
    if s in ("technology", "communication services") and ("software" in i or "information technology" in i or "it " in i):
        return "IT"
    if s == "technology":
        return "IT"
    if s == "healthcare":
        return "PHARMA"
    if "auto" in i:
        return "AUTO"
    if s == "consumer defensive":
        return "FMCG"
    if s == "real estate":
        return "REALTY"
    if s == "basic materials" and any(w in i for w in ("steel", "aluminum", "copper", "metal", "mining")):
        return "METAL"
    if s in ("energy", "utilities"):
        return "ENERGY"
    return None


def _sector_snapshot_with_finance() -> list[Any]:
    """Their sector snapshot plus Bank and Financial Services, which their list leaves out."""
    import market.indices as indices

    snaps = list(indices.get_sector_snapshot())
    have = {getattr(s, "name", "") for s in snaps}
    indices._YF_SECTOR_MAP.setdefault("FINANCE", "NIFTY_FIN_SERVICE.NS")
    extra = [k for k in ("BANK", "FINANCE") if k not in have]
    if extra:
        try:
            snaps.extend(indices._yf_sector_fallback(extra))
        except Exception:  # noqa: BLE001 - extra sectors are best effort
            pass
    return snaps


# ── registry ─────────────────────────────────────────────────
def build_equity_registry(holdings: list[dict[str, Any]]) -> Any:
    """A fresh ToolRegistry with only the allowed read tools, our sector snapshot and our holdings."""
    from agent.tools import ToolRegistry, build_registry

    full = build_registry()
    reg = ToolRegistry()
    for name in ALLOWED_TOOLS:
        if name in full._tools:
            tool = dict(full._tools[name])
            tool["parameters"] = sanitize_schema(copy.deepcopy(tool["parameters"]))
            reg._tools[name] = tool
    reg._tools["get_sector_snapshot"]["fn"] = _sector_snapshot_with_finance
    reg.register(
        name="get_holdings",
        description="The user's current Indian stock holdings (symbol, quantity, average price).",
        parameters={"type": "object", "properties": {}, "required": []},
        fn=lambda: [dict(h) for h in holdings],
        is_read_only=True,
    )
    return reg


def sanitize_schema(node: Any) -> Any:
    """Make tool schemas acceptable to strict APIs: Gemini rejects an empty string in an enum (india-trade-cli's
    web_search declares provider enum ["exa", "tavily", "duckduckgo", ""]), which failed every Gemini call."""
    if isinstance(node, dict):
        out = {k: sanitize_schema(v) for k, v in node.items()}
        if isinstance(out.get("enum"), list):
            out["enum"] = [v for v in out["enum"] if v not in ("", None)]
            if not out["enum"]:
                out.pop("enum")
            if out.get("default") == "":
                out.pop("default")
        return out
    if isinstance(node, list):
        return [sanitize_schema(v) for v in node]
    return node


# Tools the debate/synthesis model may call: a few cheap lookups. Every tool round is one more AI request, so
# rounds are also capped (AI_MAX_TOOL_ROUNDS, default 3) to stay inside the free Gemini quota.
LLM_TOOLS = ("get_stock_news", "get_market_news", "web_search", "get_upcoming_events", "get_shareholding_pattern")


def build_llm_registry(equity_registry: Any) -> Any:
    from agent.tools import ToolRegistry

    reg = ToolRegistry()
    for name in LLM_TOOLS:
        if name in equity_registry._tools:
            reg._tools[name] = dict(equity_registry._tools[name])
    return reg


def registry_report(reg: Any) -> dict[str, Any]:
    names = sorted(reg.names)
    options_like = [n for n in names if any(w in n for w in ("option", "pcr", "max_pain", "greek", "iv_", "gex", "oi_", "payoff", "hedge"))]
    broker_like = [n for n in names if n in ("get_funds", "get_positions", "get_orders")]
    return {"tools": names, "options_tools": options_like, "broker_tools": broker_like,
            "destructive_tools": reg.destructive_names()}


# ── analysts ─────────────────────────────────────────────────
def equity_analysts(registry: Any, news_llm: Any = None) -> list[Any]:
    from agent.multi_agent import (FundamentalAnalyst, NewsMacroAnalyst, RiskAnalyst, SectorRotationAnalyst,
                                   SentimentAnalyst, TechnicalAnalyst)

    news = NewsMacroAnalyst(registry)
    if news_llm is not None:
        news.set_llm(news_llm)
    return [TechnicalAnalyst(registry), FundamentalAnalyst(registry), news, SentimentAnalyst(registry),
            SectorRotationAnalyst(registry), RiskAnalyst(registry)]


FUNDAMENTAL_FIELDS = ("pe", "pb", "roe", "roce", "debt_to_equity", "revenue_growth", "profit_growth",
                      "market_cap", "promoter_holding", "eps")


def corrected_reports(reports: list[Any]) -> tuple[list[Any], list[str]]:
    """Fix two scoring problems in india-trade-cli before the scorecard and the debate see the reports:

    1. The Fundamental analyst scores 0-100 (50 = neutral) while every other analyst scores -100..+100, so even
       an empty fundamental result pushed the weighted total towards BUY. It is rescaled to -100..+100.
    2. Analysts whose data failed to load still voted (e.g. a missing breadth figure read as "weak" breadth).
       They are marked UNAVAILABLE, which their scorecard already leaves out.
    """
    out, notes = [], []
    for r in reports:
        c = copy.copy(r)
        c.key_points = list(r.key_points)
        if r.error or r.verdict in ("UNKNOWN", "UNAVAILABLE"):
            out.append(c)
            continue
        d = r.data or {}
        missing = None
        if r.analyst == "Fundamental":
            if all(d.get(k) is None for k in FUNDAMENTAL_FIELDS):
                missing = "no fundamental figures loaded"
            else:
                c.score = round((float(r.score) - 50.0) * 2.0, 1)
                notes.append(f"Fundamental score {r.score} (0-100 scale) rescaled to {c.score:+.0f} (-100..+100)")
        elif r.analyst == "News & Macro":
            if not any(d.get(k) for k in ("news", "market_news", "web_search", "finance_search_text")):
                missing = "no news articles loaded"
        elif r.analyst == "Sentiment":
            if not d.get("ad_ratio") and not d.get("fii_5d") and not d.get("dii_5d"):
                missing = "no flow or breadth data loaded"
        elif r.analyst == "Sector Rotation":
            if not d.get("sectors"):
                missing = "no sector index data loaded"
        elif r.analyst == "Risk Manager" and not d.get("vix"):
            # A failed VIX lookup reads as 0.0 ("Low. Good for directional trades"): say it is unavailable
            c.key_points = ["VIX: unavailable" if p.startswith("VIX:") else p for p in c.key_points]
            notes.append("Risk Manager: VIX unavailable")
        if missing:
            c.verdict, c.score, c.confidence = "UNAVAILABLE", 0, 0
            c.key_points = [f"Data unavailable: {missing}"] + c.key_points
            notes.append(f"{r.analyst}: {missing}; left out of the scorecard")
        out.append(c)
    return out, notes


def run_equity_pipeline(symbol: str, exchange: str, registry: Any, news_llm: Any = None) -> Any:
    """Their Stage 1 pipeline (analysis/pipeline.py) with the six equity analysts and corrected scoring."""
    from agent.multi_agent import compute_scorecard
    from analysis.pipeline import AnalysisContext, _run_parallel, build_compact_signals, should_use_fast_path

    raw = _run_parallel(equity_analysts(registry, news_llm), symbol, exchange)
    reports, corrections = corrected_reports(raw)
    scorecard = compute_scorecard(reports)
    ltp = 0.0
    for r in reports:
        if r.analyst == "Technical" and not r.error:
            ltp = r.data.get("ltp", 0.0) or r.data.get("close", 0.0) or 0.0
    ctx = AnalysisContext(symbol=symbol, exchange=exchange, reports=reports, scorecard=scorecard,
                          compact_signals=build_compact_signals(symbol, exchange, reports, ltp),
                          should_skip_debate=should_use_fast_path(scorecard), ltp=ltp)
    ctx.raw_reports, ctx.corrections = raw, corrections
    return ctx


# ── LLM ──────────────────────────────────────────────────────
def default_llm_factory(registry: Any) -> tuple[Any, Any]:
    """(deep, fast) providers from india-trade-cli's own configuration (AI_PROVIDER, GEMINI_API_KEY, ...),
    with only the small lookup-tool set."""
    from agent.core import get_deep_provider, get_fast_provider

    llm_registry = build_llm_registry(registry)
    deep = get_deep_provider(registry=llm_registry)
    return deep, get_fast_provider(registry=llm_registry, deep_provider=deep)


def text_only(provider: Any, system_prompt: str) -> Any:
    """Strip tools from an india-trade-cli provider and give it our own system prompt (IPO analysis reads only
    the document extracts it is sent)."""
    if hasattr(provider, "_tools_schema"):  # Gemini: no function declarations at all
        provider._tools_schema = []
    reg = getattr(provider, "registry", None)
    if reg is not None:
        try:
            from openai import NOT_GIVEN
        except ImportError:  # pragma: no cover
            NOT_GIVEN = None
        reg.openai_schema = lambda: NOT_GIVEN  # OpenAI-compatible (Ollama): omit the tools field
        reg.anthropic_schema = lambda: []
    provider.system_prompt = system_prompt
    return provider


def default_ipo_llm() -> Any:
    from agent.core import get_deep_provider

    from engines.india_vibe import ipo

    provider = get_deep_provider(registry=build_llm_registry(build_equity_registry([])))
    return ResilientLLM(text_only(provider, ipo.SYSTEM))


class LLMFailure(RuntimeError):
    def __init__(self, message: str, kind: str = "error"):
        super().__init__(message)
        self.kind = kind  # "quota" (daily limit used up), "model" (model not available to this key),
        #                   "rate" (still rate-limited after retries), "error"


_ERROR_TEXT = re.compile(r"^\s*\[[A-Za-z ]*(error|timed out)", re.IGNORECASE)
_MODEL_GONE = ("404", "not_found", "no longer available", "is not found", "not supported for generatecontent")
_RETRYABLE = ("429", "resource_exhausted", "503", "unavailable", "overloaded", "rate limit", "deadline", "timeout")
_LLM_LOCK = threading.Lock()
_LAST_CALL = [0.0]


class ResilientLLM:
    """Wraps an india-trade-cli provider. Their providers return API errors as text ("[Gemini error: ...]"),
    which their parser then read as a HOLD verdict. Here an error is an error: rate limits are retried with
    back-off, calls are spaced out (Gemini's free tier allows about 10 a minute), and anything else raises."""

    def __init__(self, inner: Any, min_interval: float | None = None, waits: tuple[float, ...] = (30.0, 60.0)):
        self.inner = inner
        default = 7.0 if os.environ.get("AI_PROVIDER", "gemini") == "gemini" else 0.0
        self.min_interval = float(os.environ.get("AI_MIN_INTERVAL_SECONDS", default)) if min_interval is None else min_interval
        self.waits = waits

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def _pace(self) -> None:
        with _LLM_LOCK:
            wait = _LAST_CALL[0] + self.min_interval - time.time()
            if wait > 0:
                time.sleep(wait)
            _LAST_CALL[0] = time.time()

    def chat(self, messages: list[dict[str, Any]], stream: bool = False, **kw: Any) -> str:
        attempts = len(self.waits) + 1
        for attempt in range(attempts):
            self._pace()
            try:
                text = self.inner.chat(messages=messages, stream=False, **kw)
                problem = text if isinstance(text, str) and _ERROR_TEXT.match(text) else None
            except Exception as e:  # noqa: BLE001
                text, problem = None, f"{type(e).__name__}: {e}"
            if problem is None:
                return text
            low = problem.lower()
            if "per day" in low or "perday" in low or "daily" in low:
                raise LLMFailure(f"daily free AI quota used up ({problem[:160]})", "quota")
            if any(k in low for k in _MODEL_GONE):
                model = os.environ.get("AI_MODEL", "")
                hint = f"; set AI_MODEL={DEFAULT_GEMINI_MODEL} in .env" if model != DEFAULT_GEMINI_MODEL else ""
                raise LLMFailure(f"AI model '{model}' is not available to your API key{hint} ({problem[:160]})", "model")
            if "nonetype" in low:  # Gemini sent no content (a safety or recitation stop): try once more
                if attempt < attempts - 1:
                    time.sleep(min(self.waits[attempt], 10.0))
                    continue
                raise LLMFailure("the AI returned an empty answer (Google may have stopped it as a safety or "
                                 f"recitation block) ({problem[:120]})", "error")
            if any(k in low for k in _RETRYABLE) and attempt < attempts - 1:
                time.sleep(self.waits[attempt])
                continue
            kind = "rate" if any(k in low for k in _RETRYABLE) else "error"
            raise LLMFailure(problem[:300], kind)
        raise LLMFailure("AI call failed", "error")


# ── serialisation ────────────────────────────────────────────
def _plain(obj: Any) -> Any:
    from agent.tools import _serialise

    try:
        return json.loads(json.dumps(_serialise(obj), default=str))
    except Exception:  # noqa: BLE001
        return str(obj)


def _small(data: dict[str, Any]) -> dict[str, Any]:
    """Keep scalar fields of an analyst's raw data (drops long texts and nested blobs)."""
    out = {}
    for k, v in (data or {}).items():
        if isinstance(v, (int, float, bool)) or v is None:
            out[k] = v
        elif isinstance(v, str) and len(v) <= 200:
            out[k] = v
    return out


def report_dict(r: Any) -> dict[str, Any]:
    return {"analyst": r.analyst, "verdict": r.verdict, "confidence": r.confidence, "score": float(r.score),
            "key_points": list(r.key_points), "error": r.error or None, "data": _plain(_small(r.data))}


def is_fno_plan(plan: Any) -> bool:
    text = json.dumps(_plain(plan), default=str).upper()
    return any(w in text for w in FNO_WORDS)


# ── analysis ─────────────────────────────────────────────────
_LOCK = threading.Lock()


def analyze(req: dict[str, Any], llm_factory: Callable[[Any], tuple[Any, Any]] = default_llm_factory) -> dict[str, Any]:
    """Analyse one stock. req: symbol, exchange, bars[], holdings[], capital, sector, industry, deep."""
    symbol = str(req["symbol"]).upper()
    exchange = str(req.get("exchange") or "NSE").upper()
    # deep: True / False, or "if_changed" = run the AI stage only if the scorecard verdict differs from
    # previous_verdict (saves free AI quota on days when nothing moved)
    deep_mode = req.get("deep")
    deep = bool(deep_mode)
    holdings = req.get("holdings") or []
    capital = float(req.get("capital") or 0) or None
    notes: list[str] = []
    t0 = time.time()

    with _LOCK:
        from agent.multi_agent import SectorRotationAnalyst

        # Prices from our store
        _PRICE_OVERRIDE.clear()
        bars = bars_to_frame(req.get("bars") or [])
        if not bars.empty:
            _PRICE_OVERRIDE[symbol] = bars
        else:
            notes.append("no stored prices sent; the engine fetched its own")

        # Sector for the Sector Rotation analyst
        key = sector_key(req.get("sector"), req.get("industry"))
        if key and symbol not in SectorRotationAnalyst._SECTOR_MAP:
            SectorRotationAnalyst._SECTOR_MAP[symbol] = key
        if capital:
            os.environ["TOTAL_CAPITAL"] = str(int(capital))

        registry = build_equity_registry(holdings)
        deep_llm = fast_llm = None
        if deep:
            try:
                deep_llm, fast_llm = llm_factory(registry)
                deep_llm = deep_llm if isinstance(deep_llm, ResilientLLM) else ResilientLLM(deep_llm)
                fast_llm = fast_llm if isinstance(fast_llm, ResilientLLM) else ResilientLLM(fast_llm)
            except Exception as e:  # noqa: BLE001
                notes.append(f"AI model not available, deep analysis skipped: {e}")
                deep = False

        conditional = deep_mode == "if_changed"
        # News & Macro runs in keyword mode, as in india-trade-cli's own pipeline; the AI budget goes to the debate
        ctx = run_equity_pipeline(symbol, exchange, registry)
        if conditional and deep and ctx.scorecard.verdict == req.get("previous_verdict"):
            deep = False
            notes.append(f"scorecard verdict unchanged ({ctx.scorecard.verdict}); AI debate not re-run")
        _PRICE_OVERRIDE.clear()
        sc = ctx.scorecard
        result: dict[str, Any] = {
            "symbol": symbol, "exchange": exchange, "ltp": ctx.ltp,
            "analysts": [report_dict(r) for r in ctx.reports],
            "scorecard": {"verdict": sc.verdict, "weighted_total": sc.weighted_total, "agreement": sc.agreement,
                          "scores": sc.scores, "weights": sc.weights, "conflicts": sc.conflicts},
            "compact_signals": ctx.compact_signals, "fast_path": ctx.should_skip_debate,
            "corrections": ctx.corrections, "raw_scores": {r.analyst: r.score for r in ctx.raw_reports},
            "deep": False, "notes": notes,
        }

        # Risk gate: their hard limits, fed with our portfolio
        risk_gate_context, allowed = "", None
        try:
            from engine.risk_gate import compute_allowed_actions
            from engine.risk_gate_context import format_risk_gate_for_llm

            vix = next((r.data.get("vix") for r in ctx.reports if r.analyst == "Risk Manager" and not r.error), None)
            portfolio = {h["symbol"].upper(): {"qty": h.get("quantity", 0), "avg_price": h.get("avg_cost") or 0,
                                               "current_price": h.get("last_price") or 0} for h in holdings}
            allowed = compute_allowed_actions(symbol, exchange, portfolio=portfolio, capital=capital,
                                              prices={symbol: ctx.ltp} if ctx.ltp else None, vix=vix)
            risk_gate_context = format_risk_gate_for_llm(allowed)
            result["risk_gate"] = {"allowed": allowed.allowed, "flags": list(allowed.flags),
                                   "warnings": list(allowed.warnings), "block_reason": allowed.block_reason}
        except Exception as e:  # noqa: BLE001 - non-critical, as in india-trade-cli
            notes.append(f"risk gate unavailable: {e}")

        valid = [r for r in ctx.reports if not r.error]
        if deep and not valid:
            notes.append("all analysts failed; deep analysis skipped")
        elif deep and allowed is not None and not allowed.allowed:
            notes.append(f"risk gate blocked a trade recommendation: {allowed.block_reason}")
        elif deep:
            try:
                result.update(_deep_stage(symbol, exchange, ctx, deep_llm, fast_llm, registry, risk_gate_context, notes))
            except LLMFailure as e:
                notes.append(f"AI debate failed, no AI verdict stored: {e}")
                result["ai_failed"] = e.kind

    result["seconds"] = round(time.time() - t0, 1)
    return result


def _deep_stage(symbol: str, exchange: str, ctx: Any, deep_llm: Any, fast_llm: Any, registry: Any,
                risk_gate_context: str, notes: list[str]) -> dict[str, Any]:
    """Their Stage 2: bull/bear debate (or fast path), fund-manager synthesis, trade plans, trade memory."""
    from agent.multi_agent import MultiAgentAnalyzer
    from agent.schema_parser import parse_synthesis_output
    from engine.trader import TraderAgent

    analyzer = MultiAgentAnalyzer(registry, deep_llm, parallel=True, verbose=False, fast_llm_provider=fast_llm)
    analyzer.analysts = []  # never used here; keeps the Options analyst from even being constructed in use
    if ctx.should_skip_debate:
        debate = analyzer._fast_path_debate(symbol, ctx.scorecard)
    else:
        debate = analyzer._run_debate(symbol, exchange, ctx.reports, ctx.compact_signals)
    synthesis = analyzer._run_synthesis(symbol, exchange, ctx.reports, debate, None,
                                        compact_signals=ctx.compact_signals, risk_gate_context=risk_gate_context)
    parsed = parse_synthesis_output(synthesis)

    plans: dict[str, Any] = {}
    try:
        raw_plans = TraderAgent().generate_all_plans(symbol=symbol, exchange=exchange, reports=ctx.reports,
                                                     synthesis=synthesis)
        for name, plan in (raw_plans or {}).items():
            if plan is None:
                continue
            if is_fno_plan(plan):
                notes.append(f"{name} trade plan named an F&O instrument and was dropped")
                continue
            plans[name] = _plain(dataclasses.asdict(plan) if dataclasses.is_dataclass(plan) else plan)
    except Exception as e:  # noqa: BLE001 - non-critical, as in india-trade-cli
        notes.append(f"trade plans unavailable: {e}")

    try:
        from engine.memory import trade_memory

        trade_memory.store_from_analysis(symbol=symbol, exchange=exchange, analyst_reports=ctx.reports,
                                         debate=debate, synthesis=synthesis)
    except Exception:  # noqa: BLE001 - non-critical
        pass

    return {
        "deep": True,
        "debate": _plain(dataclasses.asdict(debate)),
        "synthesis": synthesis,
        "verdict": parsed.verdict, "confidence": parsed.confidence, "strategy": parsed.strategy,
        "parsed_synthesis": _plain(parsed.model_dump() if hasattr(parsed, "model_dump") else parsed),
        "trade_plans": plans,
    }


# ── HTTP service ─────────────────────────────────────────────
def create_app(token: str, llm_factory: Callable[[Any], tuple[Any, Any]] = default_llm_factory,
               ipo_llm_factory: Callable[[], Any] = default_ipo_llm) -> Any:
    from fastapi import FastAPI, Header, HTTPException

    status = lock_down()
    install_price_injection()
    commit = _engine_commit()
    app = FastAPI(title="portfolio-bot India engine", docs_url=None, redoc_url=None, openapi_url=None)

    def check(t: str | None) -> None:
        if not token or t != token:
            raise HTTPException(401, "bad engine token")

    @app.get("/health")
    def health(x_engine_token: str | None = Header(default=None)) -> dict[str, Any]:
        check(x_engine_token)
        import brokers.session as session
        from engine import trader

        reg = build_equity_registry([])
        return {"ok": True, "engine_commit": commit, "analysts": list(EQUITY_ANALYSTS),
                "brokers_connected": len(session.get_all_brokers()), "fno_lot_sizes": len(trader.LOT_SIZES),
                "lockdown": status, "ai_provider": os.environ.get("AI_PROVIDER"), "ai_model": os.environ.get("AI_MODEL"),
                **registry_report(reg)}

    @app.post("/analyze")
    def analyze_endpoint(req: dict[str, Any], x_engine_token: str | None = Header(default=None)) -> dict[str, Any]:
        check(x_engine_token)
        if not req.get("symbol"):
            raise HTTPException(422, "symbol is required")
        return analyze(copy.deepcopy(req), llm_factory)

    @app.post("/ipo/analyze")
    def ipo_endpoint(req: dict[str, Any], x_engine_token: str | None = Header(default=None)) -> dict[str, Any]:
        """AI analysis of an IPO from its offer document extracts (no tools, no market data fetched here)."""
        check(x_engine_token)
        if not req.get("company") or not req.get("sections"):
            raise HTTPException(422, "company and sections are required")
        from engines.india_vibe import ipo

        started = time.time()
        try:
            result = ipo.analyze_ipo(copy.deepcopy(req), ipo_llm_factory())
        except LLMFailure as e:
            print(f"[ipo] AI failed ({e.kind}): {e}", flush=True)
            return {"ok": False, "ai_failed": e.kind, "error": str(e)}
        print(f"[ipo] done in {time.time() - started:.0f}s: {(result.get('verdict') or {}).get('verdict')}", flush=True)
        return {"ok": True, **result, "seconds": round(time.time() - started, 1),
                "ai_model": os.environ.get("AI_MODEL")}

    return app


def _engine_commit() -> str:
    pinned = ENGINE_DIR / "PINNED_COMMIT"
    if pinned.exists():
        return pinned.read_text(encoding="utf-8").strip()[:12]
    head = ENGINE_DIR / ".git" / "HEAD"
    try:
        ref = head.read_text().strip()
        if ref.startswith("ref:"):
            return (ENGINE_DIR / ".git" / ref.split(" ", 1)[1]).read_text().strip()[:12]
        return ref[:12]
    except OSError:
        return "unknown"


def main() -> None:
    import uvicorn

    token = os.environ.get("INDIA_ENGINE_TOKEN", "")
    if not token:
        raise SystemExit("INDIA_ENGINE_TOKEN must be set (the backend sets it when it starts this service)")
    port = int(os.environ.get("INDIA_ENGINE_PORT", "8765"))
    uvicorn.run(create_app(token), host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
