"""Grey market premium (GMP) from free web search: search results and the pages they point to.

GMP is unofficial: it comes from grey-market dealers via IPO websites and news. Every value found is kept with
its source, implausible numbers are rejected (e.g. the issue price itself, or a percentage that doesn't match
the price), and the figure shown is the median across sources.
"""

from __future__ import annotations

import html
import logging
import re
import statistics
from typing import Any, Callable
from urllib.parse import parse_qs, quote_plus, unquote, urlparse

from backend.ipo.sebi import tokens

log = logging.getLogger(__name__)
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0 Safari/537.36")
SKIP_DOMAINS = ("youtube.", "facebook.", "instagram.", "twitter.", "x.com", "linkedin.", "reddit.", "t.me",
                "telegram.", "whatsapp.", "duckduckgo.", "bing.", "google.")
MAX_PAGES = 4

Searcher = Callable[[str], list[dict[str, str]]]
TextFetcher = Callable[[str], str]


# ── web search ───────────────────────────────────────────────
def _get(url: str, timeout: float = 8.0) -> str:
    import httpx

    r = httpx.get(url, headers={"User-Agent": UA, "Accept-Language": "en-IN,en;q=0.9"}, timeout=timeout,
                  follow_redirects=True)
    r.raise_for_status()
    return r.text[:2_000_000]


def parse_ddg(page: str) -> list[dict[str, str]]:
    out = []
    for m in re.finditer(r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>(.*?)(?=<a[^>]+class="result__a"|$)',
                         page, re.S):
        href = html.unescape(m.group(1))
        if "uddg=" in href:
            href = unquote(parse_qs(urlparse(href if href.startswith("http") else "https:" + href).query).get("uddg", [""])[0])
        snip = re.search(r'class="result__snippet"[^>]*>(.*?)</a>', m.group(3), re.S)
        out.append({"url": href, "title": _clean(m.group(2)), "snippet": _clean(snip.group(1)) if snip else ""})
    return out


def parse_bing(page: str) -> list[dict[str, str]]:
    out = []
    for m in re.finditer(r'<li class="b_algo"(.*?)</li>', page, re.S):
        block = m.group(1)
        a = re.search(r'<h2[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', block, re.S)
        if not a:
            continue
        p = re.search(r"<p[^>]*>(.*?)</p>", block, re.S)
        out.append({"url": html.unescape(a.group(1)), "title": _clean(a.group(2)), "snippet": _clean(p.group(1)) if p else ""})
    return out


def web_search(query: str, fetch: TextFetcher = _get) -> list[dict[str, str]]:
    """DuckDuckGo's HTML results, then Bing's if DuckDuckGo returned nothing (both free, no key)."""
    results: list[dict[str, str]] = []
    for url, parse in ((f"https://html.duckduckgo.com/html/?q={quote_plus(query)}&kl=in-en", parse_ddg),
                       (f"https://www.bing.com/search?q={quote_plus(query)}&cc=IN&setlang=en", parse_bing)):
        try:
            results = [r for r in parse(fetch(url)) if r["url"].startswith("http")]
        except Exception as e:  # noqa: BLE001 - try the next engine
            log.info("web search via %s failed: %s", url.split("/")[2], e)
            results = []
        if results:
            break
    return results


# ── extraction ───────────────────────────────────────────────
def _clean(s: str) -> str:
    s = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


NUM = r"(-?\d{1,5}(?:\.\d{1,2})?)"
# "+₹86", "-₹5", "+₹86 20.24% of price": a signed rupee figure is a premium (prices are never signed)
SIGNED = re.compile(r"(?<![\d\w])([+\-−])\s?₹\s?(\d{1,5}(?:\.\d{1,2})?)(?:\s*\(?\s*[+\-−]?\s*(\d{1,3}(?:\.\d{1,2})?)\s*%(?:\s*of\s*(?:the\s*)?(?:issue\s*)?price)?\)?)?", re.I)
NO_GMP = re.compile(r"\bno\s+gmp\b|\bgmp\s*(?::|is)?\s*(?:n/?a|nil|not available)\b", re.I)
WITH_PCT = re.compile(r"(?:₹|Rs\.?|INR)\s*" + NUM + r"\s*\(\s*" + NUM + r"\s*%\s*\)", re.I)
AFTER_GMP = re.compile(r"\bGMP\b[^0-9₹\-%]{0,45}(?:₹|Rs\.?|INR)?\s*" + NUM + r"(?!\s*%|\d|\s*(?:lots?|shares|x\b|times))", re.I)


def _plausible(gmp: float, pct: float | None, price: float | None) -> bool:
    if abs(gmp) >= 10000 or (1990 <= abs(gmp) <= 2100 and float(gmp).is_integer()):
        return False  # years and garbage
    if price:
        if abs(gmp) == price or abs(gmp) > price * 1.5:
            return False
        if pct is not None and abs(pct - gmp / price * 100) > 2.5:
            return False
    return True


def extract_gmp(text: str, company: str, price: float | None) -> list[tuple[float | None, float | None, str]]:
    """Candidate (gmp, pct, context) values near mentions of the company in *text*. gmp None = the page says
    "No GMP" for this IPO."""
    words = tokens(company)
    if not words:
        return []
    out = []
    low = text.lower()
    starts = [m.start() for m in re.finditer(re.escape(words[0]), low)]
    for pos in starts[:40]:
        window = text[pos:pos + 420]
        if len(words) > 1 and words[1] not in window.lower()[:80]:
            continue
        best = None  # the plausible value closest to the company name wins
        none_at = NO_GMP.search(window[:260])
        for m in SIGNED.finditer(window[:260]):
            gmp = float(m.group(2)) * (-1 if m.group(1) in "-−" else 1)
            pct = float(m.group(3)) * (-1 if m.group(1) in "-−" else 1) if m.group(3) else None
            if _plausible(gmp, pct, price):
                best = (m.start(), gmp, pct, window[max(0, m.start() - 60):m.end() + 30].strip())
                break
        if none_at and (best is None or none_at.start() < best[0]):
            out.append((None, None, window[max(0, none_at.start() - 60):none_at.end() + 20].strip()))
            continue
        if best:
            out.append(best[1:])
            continue
        for rx in (WITH_PCT, AFTER_GMP):
            for m in rx.finditer(window):
                gmp = float(m.group(1))
                pct = float(m.group(2)) if rx is WITH_PCT else None
                if _plausible(gmp, pct, price):
                    if best is None or m.start() < best[0]:
                        best = (m.start(), gmp, pct, window[max(0, m.start() - 60):m.end() + 30].strip())
                    break
        if best:
            out.append(best[1:])
    return out


THEIPOLIST = "https://theipolist.in/"
_CACHE: dict[str, tuple[float, str]] = {}
_CACHE_LOCK = __import__("threading").Lock()
CACHE_SECONDS = 900  # one fetch of a list page serves every IPO in a refresh


def cached_text(url: str, fetch: TextFetcher) -> str:
    import time

    with _CACHE_LOCK:
        hit = _CACHE.get(url)
        if hit and time.time() - hit[0] < CACHE_SECONDS:
            return hit[1]
    text = _clean(fetch(url))
    with _CACHE_LOCK:
        _CACHE[url] = (time.time(), text)
    return text


def clear_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


def slug(company: str) -> str:
    return "-".join(tokens(company))


def from_theipolist(company: str, price: float | None, fetch: TextFetcher) -> tuple[dict[str, Any] | None, str | None]:
    """GMP from theipolist.in: its home page lists every open and upcoming IPO with "+₹86 20.24% of price" or
    "No GMP"; an IPO not on it is tried on its own page (/ipo-details/<name>). Returns (source, note)."""
    pages = [THEIPOLIST, f"{THEIPOLIST}ipo-details/{slug(company)}"]
    for url in pages:
        try:
            text = cached_text(url, fetch)
        except Exception as e:  # noqa: BLE001 - try the next page
            log.info("theipolist %s failed: %s", url, e)
            continue
        cands = extract_gmp(text, company, price)
        if not cands:
            continue
        gmp, pct, ctx = cands[0]
        if gmp is None:
            return None, "theipolist.in shows no GMP for this IPO yet"
        return {"url": url, "title": "The IPO List", "domain": "theipolist.in", "gmp": gmp,
                "gmp_pct": pct if pct is not None else (round(gmp / price * 100, 2) if price else None),
                "context": ctx[:220]}, None
    return None, None


def lookup_gmp(company: str, price_high: float | None, search: Searcher | None = None,
               fetch: TextFetcher = _get, use_theipolist: bool = True) -> dict[str, Any]:
    """GMP from theipolist.in plus a web search, the median across sources, with every source listed."""
    name = " ".join(tokens(company)) or company
    query = f"{name} IPO GMP today"
    sources: list[dict[str, Any]] = []
    notes: list[str] = []
    if use_theipolist:
        src, note = from_theipolist(company, price_high, fetch)
        if src:
            sources.append(src)
        if note:
            notes.append(note)
    try:
        results = (search or (lambda q: web_search(q, fetch)))(query)
    except Exception as e:  # noqa: BLE001 - the search is a second opinion
        log.info("GMP web search failed: %s", e)
        results = []
    seen_domains: set[str] = {"theipolist.in"}
    for r in results:
        domain = urlparse(r["url"]).netloc.lower().removeprefix("www.")
        if any(s in domain for s in SKIP_DOMAINS) or domain in seen_domains:
            continue
        cands = [c for c in extract_gmp(r.get("snippet", "") + " " + r.get("title", ""), company, price_high) if c[0] is not None]
        if not cands and len(seen_domains) <= MAX_PAGES:
            seen_domains.add(domain)
            try:
                cands = [c for c in extract_gmp(_clean(fetch(r["url"])), company, price_high) if c[0] is not None]
            except Exception as e:  # noqa: BLE001 - one bad page shouldn't stop the rest
                log.info("GMP page %s failed: %s", r["url"], e)
        if cands:
            gmp, pct, ctx = cands[0]
            sources.append({"url": r["url"], "title": r.get("title", "")[:140], "domain": domain, "gmp": gmp,
                            "gmp_pct": pct if pct is not None else (round(gmp / price_high * 100, 2) if price_high else None),
                            "context": ctx[:220]})
    # one value per website
    by_domain: dict[str, dict[str, Any]] = {}
    for s in sources:
        by_domain.setdefault(s["domain"], s)
    values = [s["gmp"] for s in by_domain.values()]
    out: dict[str, Any] = {"query": query, "sources": list(by_domain.values()), "results_checked": len(results)}
    if not values:
        out.update({"gmp": None, "gmp_pct": None,
                    "note": "; ".join(notes) or "No GMP found on theipolist.in or in web results "
                                                "(common before the grey market starts trading an IPO)."})
        return out
    gmp = round(statistics.median(values), 2)
    out.update({"gmp": gmp, "gmp_pct": round(gmp / price_high * 100, 2) if price_high else None,
                "est_listing": round(price_high + gmp, 2) if price_high else None,
                "spread": round(max(values) - min(values), 2), "count": len(values)})
    if len(values) > 1 and price_high and (max(values) - min(values)) > 0.1 * price_high:
        out["note"] = "Sources disagree by more than 10% of the price; treat with extra caution."
    return out
