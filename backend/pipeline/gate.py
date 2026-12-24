"""Phase 1 gate: every holding loads with 2 years of clean daily prices."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from backend.storage.db import Database


def evaluate_gate(db: Database) -> dict[str, Any]:
    holdings = db.position_symbol_ids()
    quality: dict[str, list[dict]] = defaultdict(list)
    for q in db.latest_quality():
        quality[q["symbol_id"]].append(q)

    rows = []
    for sid in holdings:
        checks = quality.get(sid, [])
        first, last, count = db.price_range(sid)
        if not checks:
            status, problems = "fail", ["not loaded yet: run a refresh"]
        else:
            statuses = {c["status"] for c in checks}
            status = "fail" if "fail" in statuses else ("warn" if "warn" in statuses else "pass")
            problems = [f"{c['check_name']}: {c['detail']}" for c in checks if c["status"] != "pass"]
        rows.append({"symbol_id": sid, "status": status, "bars": count,
                     "first": str(first) if first else None, "last": str(last) if last else None,
                     "problems": problems})

    failed = [r for r in rows if r["status"] == "fail"]
    warned = [r for r in rows if r["status"] == "warn"]
    passed = bool(rows) and not failed
    if not rows:
        message = "No holdings yet: log in to Zerodha and/or upload a US CSV, then refresh."
    elif passed and not warned:
        message = f"Gate passed: all {len(rows)} holdings have clean daily prices for the full history."
    elif passed:
        message = f"Gate passed with {len(warned)} warning(s) to review."
    else:
        message = f"Gate not passed: {len(failed)} of {len(rows)} holdings have a failing check."
    return {"passed": passed, "message": message, "holdings": rows,
            "counts": {"total": len(rows), "pass": len(rows) - len(failed) - len(warned),
                       "warn": len(warned), "fail": len(failed)}}


FNO_WORDS = (" CE", " PE", " FUT", "NFO", "NRML", "OPTION", "STRADDLE", "STRANGLE", "SPREAD", "IRON CONDOR")
EQUITY_ANALYSTS = ["Technical", "Fundamental", "News & Macro", "Sentiment", "Sector Rotation", "Risk Manager"]


def evaluate_india_gate(db: Database, engine_status: dict[str, Any]) -> dict[str, Any]:
    """Phase 2 gate: every Indian holding analysed, with no F&O and no order function reachable."""
    import json

    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str) -> None:
        checks.append({"check": name, "status": "pass" if ok else "fail", "detail": detail})

    health = (engine_status or {}).get("health") or {}
    if not engine_status.get("installed", True):
        add("engine_installed", False, "India engine not installed: run: python scripts/setup_india_engine.py")
    elif not health:
        add("engine_running", False, engine_status.get("error") or "India engine not running yet")
    else:
        add("equity_analysts_only", health.get("analysts") == EQUITY_ANALYSTS,
            f"analysts: {', '.join(health.get('analysts') or [])}")
        add("no_options_tools", health.get("options_tools") == [],
            "options tools: " + (", ".join(health.get("options_tools") or []) or "none"))
        add("no_order_or_broker_tools", not health.get("broker_tools") and not health.get("destructive_tools"),
            "broker/order tools: " + (", ".join((health.get("broker_tools") or []) + (health.get("destructive_tools") or [])) or "none"))
        add("no_broker_session", health.get("brokers_connected") == 0 and health.get("fno_lot_sizes") == 0,
            f"brokers connected: {health.get('brokers_connected')}, F&O lot sizes loaded: {health.get('fno_lot_sizes')}")

    indian = db.position_symbol_ids("IN")
    latest = {a["symbol_id"]: a for a in db.latest_analyses()}
    missing = [s for s in indian if s not in latest]
    add("every_holding_analysed", bool(indian) and not missing,
        f"{len(indian) - len(missing)} of {len(indian)} Indian holdings analysed"
        + (f"; missing: {', '.join(missing)}" if missing else ""))

    bad = []
    for sid in indian:
        full = db.latest_analysis(sid)
        if not full:
            continue
        result = full.get("result") or {}
        names = [a.get("analyst") for a in result.get("analysts", [])]
        if "Options" in names:
            bad.append(f"{sid}: Options analyst ran")
        if any(w in json.dumps(result.get("trade_plans") or {}).upper() for w in FNO_WORDS):
            bad.append(f"{sid}: F&O trade plan stored")
    add("no_fno_in_results", not bad, "; ".join(bad) or "no Options analyst and no F&O plans in stored results")

    passed = all(c["status"] == "pass" for c in checks)
    failed = [c for c in checks if c["status"] != "pass"]
    message = ("Phase 2 gate passed: every Indian holding analysed, no F&O, no order function reachable."
               if passed else f"Phase 2 gate not passed: {len(failed)} check(s) failing.")
    return {"passed": passed, "message": message, "checks": checks}


if __name__ == "__main__":  # python -m backend.pipeline.gate
    import json

    from backend.config import get_settings

    settings = get_settings()
    result = evaluate_gate(Database(settings.db_path))
    print(result["message"])
    for r in result["holdings"]:
        mark = {"pass": "OK  ", "warn": "WARN", "fail": "FAIL"}[r["status"]]
        print(f"  {mark} {r['symbol_id']:<20} {r['bars']:>5} bars  {r['first']} to {r['last']}")
        for p in r["problems"]:
            print(f"         - {p}")
    raise SystemExit(0 if result["passed"] else 1)
