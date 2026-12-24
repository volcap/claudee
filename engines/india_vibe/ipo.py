"""AI analysis of an IPO from its offer document: facts, bull case, bear case, verdict.

india-trade-cli has no IPO features, so this follows the shape of its stock debate (bull and bear researchers,
then a fund-manager synthesis) using its LLM providers, wrapped in ResilientLLM (pacing, retries, real errors)
and with no tools: the model reads only the document extracts and market data it is given.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

SYSTEM = ("You are a careful Indian equity research analyst who evaluates IPOs from SEBI offer documents (DRHP/RHP). "
          "Use only the document text and market data provided. Never invent numbers; write null when a figure is "
          "not in the text. Amounts in ₹ crore unless stated. Be concise and specific.")

FACTS_PROMPT = """Read these extracts from the offer document of {company} and return ONE JSON object, no prose, with:
{{
 "business": "2-3 sentences: what the company does, segments, customers, geography",
 "industry": "1-2 sentences on the industry and growth outlook as stated",
 "promoters": "promoter names / group",
 "issue": {{"type": "Fresh / OFS / Fresh + OFS", "fresh_cr": number|null, "ofs_cr": number|null,
            "objects": ["use of fresh proceeds, with ₹ crore where given"], "selling_shareholders": "who sells in the OFS"}},
 "financials": [{{"period": "FY2026 / 6M Sep-2026 ...", "revenue_cr": n, "ebitda_cr": n, "pat_cr": n, "net_worth_cr": n,
                  "total_borrowings_cr": n, "total_assets_cr": n}}],
 "kpis": {{"roe_pct": n, "roce_pct": n, "ebitda_margin_pct": n, "pat_margin_pct": n, "debt_equity": n}},
 "valuation": {{"eps": n, "pe_at_upper_band": n, "peers": [{{"name": "...", "pe": n, "ronw_pct": n}}], "comment": "cheap/fair/expensive vs peers, why"}},
 "promoter_holding": {{"pre_pct": n, "post_pct": n}},
 "strengths": ["up to 5 concrete strengths from the document"],
 "risks": ["up to 8 most material risks, one line each"],
 "red_flags": ["concrete warning signs if present: negative operating cash flow, losses, high debt, heavy OFS / promoters exiting, customer or supplier concentration, large related-party dealings, pledged shares, material litigation or regulatory action, qualified audit, contingent liabilities large vs net worth, recent big equity issues at much lower prices"],
 "litigation": "one line summary of material litigation"
}}

Market data: {market}

Document extracts:
{sections}"""

BULL_PROMPT = """You are the BULL analyst for the {company} IPO. Using only the facts and market data below, make the
strongest honest case for APPLYING: growth, quality, valuation vs peers, use of proceeds, demand signals
(subscription, GMP). Cite numbers. 150-250 words.

Facts: {facts}
Market data: {market}"""

BEAR_PROMPT = """You are the BEAR analyst for the {company} IPO. Using only the facts and market data below, make the
strongest honest case for AVOIDING it: valuation, OFS exits, red flags, risks, weak cash flow or debt, concentration,
litigation, how much of the price the grey market already discounts. Cite numbers. 150-250 words.

Facts: {facts}
Market data: {market}"""

VERDICT_PROMPT = """You are an IPO fund manager. Weigh the bull and bear cases for {company} and return ONE JSON object:
{{
 "verdict": "APPLY" | "APPLY FOR LISTING GAINS" | "NEUTRAL" | "AVOID",
 "confidence": 0-100,
 "listing_view": "Positive" | "Neutral" | "Negative",
 "long_term_view": "Positive" | "Neutral" | "Negative",
 "summary": "3-4 sentences a retail investor can act on",
 "key_positives": ["3-5"],
 "key_negatives": ["3-5"],
 "suitable_for": "who this suits (e.g. long-term investors with high risk appetite) or 'no one at this price'",
 "winner": "BULL" | "BEAR" | "DRAW"
}}
Rules: APPLY = good business at a fair price for holding 3+ years. APPLY FOR LISTING GAINS = strong demand/GMP but
long-term case weak or pricey. AVOID when red flags or valuation clearly outweigh positives. GMP is unofficial and
volatile: never base the verdict on GMP alone.

Bull case: {bull}
Bear case: {bear}
Facts: {facts}
Market data: {market}"""


def parse_json(text: str) -> dict[str, Any]:
    """The first JSON object in a model reply (tolerates code fences and stray prose)."""
    if not isinstance(text, str):
        return {}
    t = re.sub(r"```(?:json)?", "", text)
    start, end = t.find("{"), t.rfind("}")
    if start < 0 or end <= start:
        return {}
    chunk = t[start:end + 1]
    for candidate in (chunk, re.sub(r",\s*([}\]])", r"\1", chunk)):
        try:
            v = json.loads(candidate)
            return v if isinstance(v, dict) else {}
        except json.JSONDecodeError:
            continue
    return {}


def _ask(llm: Any, prompt: str, step: str = "") -> str:
    started = time.time()
    print(f"[ipo] {step}: sending {len(prompt):,} characters to the AI", flush=True)
    reply = llm.chat(messages=[{"role": "user", "content": prompt}], stream=False)
    print(f"[ipo] {step}: {len(reply or ''):,} characters back in {time.time() - started:.0f}s", flush=True)
    return reply


def _sections_text(sections: dict[str, str], labels: dict[str, str]) -> str:
    parts = []
    for key, text in sections.items():
        if text:
            parts.append(f"### {labels.get(key, key)}\n{text}")
    return "\n\n".join(parts)


VERDICTS = ("APPLY FOR LISTING GAINS", "APPLY", "NEUTRAL", "AVOID")


def analyze_ipo(req: dict[str, Any], llm: Any) -> dict[str, Any]:
    """req: company, sections {key: text}, labels {key: label}, market {price band, lot, size, subscription, gmp...}.

    Raises LLMFailure (from ResilientLLM) if the AI fails; nothing partial is returned as a verdict.
    """
    company = req["company"]
    market = json.dumps(req.get("market") or {}, default=str)
    text = _sections_text(req.get("sections") or {}, req.get("labels") or {})
    print(f"[ipo] {company}: {len(req.get('sections') or {})} document sections", flush=True)
    facts_raw = _ask(llm, FACTS_PROMPT.format(company=company, market=market, sections=text), "facts")
    facts = parse_json(facts_raw)
    if not facts:
        facts = {"note": "The AI did not return structured facts; the debate used its plain-text summary.",
                 "text": str(facts_raw)[:4000]}
    facts_json = json.dumps(facts, default=str)[:12000]
    bull = _ask(llm, BULL_PROMPT.format(company=company, facts=facts_json, market=market), "bull case")
    bear = _ask(llm, BEAR_PROMPT.format(company=company, facts=facts_json, market=market), "bear case")
    verdict_raw = _ask(llm, VERDICT_PROMPT.format(company=company, bull=bull, bear=bear, facts=facts_json, market=market), "verdict")
    verdict = parse_json(verdict_raw)
    v = str(verdict.get("verdict", "")).upper().strip()
    verdict["verdict"] = next((x for x in VERDICTS if x in v), None)
    try:
        verdict["confidence"] = max(0, min(100, int(verdict.get("confidence"))))
    except (TypeError, ValueError):
        verdict["confidence"] = None
    if verdict["verdict"] is None:
        verdict["note"] = "The AI's verdict could not be read; see the bull and bear cases."
        verdict["raw"] = str(verdict_raw)[:3000]
    return {"facts": facts, "bull": bull, "bear": bear, "verdict": verdict, "sections_used": list((req.get("sections") or {}).keys())}
