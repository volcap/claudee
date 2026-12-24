"""Quarterly shareholding pattern (promoter, FII, DII, mutual funds...) from NSE's XBRL filings.

Adapted from india-trade-cli (analysis/fundamental.py, MIT licence): same NSE endpoints and XBRL contexts, but
reading the last few quarters instead of only the latest, so quarter-on-quarter changes can be shown.
"""

from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from datetime import date
from typing import Any, Callable

from backend.ipo.nse import parse_date

log = logging.getLogger(__name__)

MASTER = "/api/corporate-share-holdings-master?index=equities&symbol={symbol}"
CONTEXTS = {
    "ShareholdingOfPromoterAndPromoterGroup_ContextI": "promoter",
    "InstitutionsForeign_ContextI": "fii",
    "InstitutionsDomestic_ContextI": "dii",
    "NonInstitutions_ContextI": "retail",
    "MutualFundsOrUTI_ContextI": "mf",
    "InsuranceCompanies_ContextI": "insurance",
    "PublicShareholding_ContextI": "public",
}
FIELDS = ("promoter", "fii", "dii", "mf", "insurance", "retail", "public")


def parse_xbrl(text: str) -> dict[str, Any]:
    """Shareholding percentages from one NSE XBRL filing."""
    out: dict[str, Any] = {}
    root = ET.fromstring(text.encode("utf-8") if isinstance(text, str) else text)
    for elem in root.iter():
        tag = elem.tag.split("}")[-1]
        ctx = elem.get("contextRef", "")
        if tag == "ShareholdingAsAPercentageOfTotalNumberOfShares" and ctx in CONTEXTS:
            try:
                v = float(elem.text)
            except (TypeError, ValueError):
                continue
            out[CONTEXTS[ctx]] = round(v * 100 if v <= 1.0 else v, 2)  # filings give a fraction; guard against %
        elif tag == "WhetherAnySharesHeldByPromotersAreEncumberedUnderPledged" and ctx == "MainI":
            out["pledged"] = (elem.text or "").strip().lower() == "true"
    return out


def quarters_from_master(master: Any) -> list[dict[str, Any]]:
    """[{quarter_end, xbrl}] newest first, one per quarter (revised filings keep the latest submission)."""
    if not isinstance(master, list):
        return []
    seen: dict[date, dict[str, Any]] = {}
    for rec in master:
        if not isinstance(rec, dict):
            continue
        q = parse_date(rec.get("date") or rec.get("quarter") or rec.get("asOnDate"))
        url = rec.get("xbrl") or rec.get("xbrlFile") or ""
        if not q or not str(url).startswith("http"):
            continue
        seen.setdefault(q, {"quarter_end": q, "xbrl": url, "promoter_master": rec.get("pr_and_prgrp")})
    return sorted(seen.values(), key=lambda r: r["quarter_end"], reverse=True)


def fetch_symbol(get_json: Callable[[str], Any], get_text: Callable[[str], str], symbol: str,
                 have: set[date], want: int = 3) -> tuple[list[dict[str, Any]], str | None]:
    """The latest *want* quarters for a symbol, skipping quarters already stored. Returns (rows, error)."""
    try:
        quarters = quarters_from_master(get_json(MASTER.format(symbol=symbol)))
    except Exception as e:  # noqa: BLE001
        return [], f"{symbol}: {e}"
    if not quarters:
        return [], f"{symbol}: no shareholding filings listed"
    rows = []
    for q in quarters[:want]:
        if q["quarter_end"] in have:
            continue
        try:
            parsed = parse_xbrl(get_text(q["xbrl"]))
        except Exception as e:  # noqa: BLE001 - one bad filing shouldn't lose the others
            log.info("shareholding XBRL %s %s failed: %s", symbol, q["quarter_end"], e)
            continue
        if any(k in parsed for k in FIELDS):
            rows.append({"symbol": symbol, "quarter_end": q["quarter_end"], **parsed})
    return rows, None


def changes(history: list[dict[str, Any]]) -> dict[str, Any]:
    """Latest quarter and its change vs the previous quarter (percentage points), from rows newest first."""
    if not history:
        return {}
    latest = history[0]
    prev = history[1] if len(history) > 1 else None
    out = {"quarter_end": latest["quarter_end"], "prev_quarter": prev["quarter_end"] if prev else None,
           "pledged": latest.get("pledged")}
    for f in FIELDS:
        out[f] = latest.get(f)
        a, b = latest.get(f), (prev or {}).get(f)
        out[f"{f}_chg"] = round(a - b, 2) if a is not None and b is not None else None
    return out
