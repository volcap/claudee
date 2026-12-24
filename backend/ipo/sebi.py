"""Find an IPO's offer documents (RHP, DRHP, abridged prospectus) in SEBI's public filings."""

from __future__ import annotations

import html
import logging
import re
from datetime import datetime
from typing import Any, Callable
from urllib.parse import unquote

log = logging.getLogger(__name__)

SEBI = "https://www.sebi.gov.in"
LISTINGS = {  # Public issues listings: red herring documents filed with ROC, draft offer documents filed with SEBI
    "RHP": f"{SEBI}/sebiweb/home/HomeAction.do?doListing=yes&sid=3&ssid=15&smid=11",
    "DRHP": f"{SEBI}/sebiweb/home/HomeAction.do?doListing=yes&sid=3&ssid=15&smid=10",
}
SEARCH = f"{SEBI}/sebiweb/ajax/home/getnewslistinfo.jsp"
SMID = {"RHP": "11", "DRHP": "10"}
STOP = {"limited", "ltd", "private", "pvt", "the", "and", "co", "company", "corporation", "corp", "of", "india"}

TextFetcher = Callable[[str], str]
SearchPoster = Callable[[str, dict[str, str]], str]


def tokens(name: str) -> list[str]:
    words = re.sub(r"[^a-z0-9 ]", " ", html.unescape(name).lower()).split()
    keep = [w for w in words if w not in STOP and w not in ("drhp", "rhp", "prospectus", "draft", "red", "herring",
                                                              "abridged", "addendum", "offer", "document")]
    return keep or words


def match_score(company: str, title: str) -> float:
    a, b = tokens(company), set(tokens(title))
    if not a:
        return 0.0
    hits = sum(1 for w in a if w in b)
    score = hits / len(a)
    return score + (0.05 if a[0] in b else 0.0)  # the first word is the most distinctive


def parse_listing(page: str) -> list[dict[str, Any]]:
    """Filing links with their dates from a SEBI listing page (or its AJAX fragment)."""
    out = []
    for m in re.finditer(r"<tr[^>]*>(.*?)</tr>", page, re.S | re.I):
        row = m.group(1)
        a = re.search(r"<a[^>]+href=['\"]([^'\"]*filings/public-issues/[^'\"]+\.html)['\"][^>]*>(.*?)</a>", row, re.S | re.I)
        if not a:
            continue
        d = re.search(r"([A-Z][a-z]{2} \d{1,2}, \d{4})", row)
        title = re.sub(r"<[^>]+>", "", a.group(2)).strip()
        url = a.group(1) if a.group(1).startswith("http") else SEBI + "/" + a.group(1).lstrip("./")
        filed = None
        if d:
            try:
                filed = datetime.strptime(d.group(1), "%b %d, %Y").date().isoformat()
            except ValueError:
                pass
        out.append({"title": html.unescape(title), "url": url, "filed": filed})
    return out


def parse_filing(page: str) -> list[dict[str, str]]:
    """PDF links on a filing page: the main document (attachdocs) and extras (commondocs: abridged, addendum)."""
    text = html.unescape(page)
    docs, seen = [], set()
    for m in re.finditer(r"https?://www\.sebi\.gov\.in/sebi_data/(attachdocs|commondocs)/[^\"'<>]+?\.pdf", text, re.I):
        url = m.group(0).replace(" ", "%20")
        if url in seen:
            continue
        seen.add(url)
        name = unquote(url.rsplit("/", 1)[-1]).lower()
        if m.group(1).lower() == "attachdocs":
            kind = "main"
        elif "abridg" in name:
            kind = "Abridged"
        elif "addendum" in name or "adrhp" in name:
            kind = "Addendum"
        else:
            kind = "Document"
        docs.append({"kind": kind, "url": url})
    return docs


def ajax_search(post: SearchPoster, company: str, which: str) -> str:
    smid = SMID[which]
    return post(SEARCH, {
        "nextValue": "1", "next": "s", "search": " ".join(tokens(company)[:3]), "fromDate": "", "toDate": "",
        "fromYear": "", "toYear": "", "deptId": "", "sid": "3", "ssid": "15", "smid": smid, "ssidhidden": "15",
        "intmid": "-1", "sText": "Filings", "ssText": "Public Issues",
        "smText": "Red Herring Documents filed with ROC" if which == "RHP" else "Draft Offer Documents filed with SEBI",
        "doDirect": "-1",
    })


def find_documents(company: str, fetch: TextFetcher, post: SearchPoster | None = None) -> tuple[list[dict[str, Any]], list[str]]:
    """RHP first (the final terms), then DRHP. Returns documents (kind, url, title, filed, page) and notes."""
    found: list[dict[str, Any]] = []
    notes: list[str] = []
    for which, listing_url in LISTINGS.items():
        candidates: list[dict[str, Any]] = []
        try:
            candidates = parse_listing(fetch(listing_url))
        except Exception as e:  # noqa: BLE001
            notes.append(f"SEBI {which} list: {e}")
        best = max(candidates, key=lambda c: match_score(company, c["title"]), default=None)
        if (best is None or match_score(company, best["title"]) < 0.75) and post is not None:
            try:
                more = parse_listing(ajax_search(post, company, which))
                best = max(more + candidates, key=lambda c: match_score(company, c["title"]), default=None)
            except Exception as e:  # noqa: BLE001
                notes.append(f"SEBI {which} search: {e}")
        if best is None or match_score(company, best["title"]) < 0.75:
            continue
        try:
            for d in parse_filing(fetch(best["url"])):
                kind = which if d["kind"] == "main" else d["kind"]
                found.append({"kind": kind, "url": d["url"], "title": best["title"], "filed": best["filed"], "page": best["url"]})
        except Exception as e:  # noqa: BLE001
            notes.append(f"SEBI filing page {best['url']}: {e}")
    if not found:
        notes.append("No matching RHP or DRHP found in SEBI's recent filings; paste a link or upload the PDF.")
    return found, notes


def http_get_text(url: str) -> str:
    import httpx

    r = httpx.get(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                              "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"},
                  timeout=30, follow_redirects=True)
    r.raise_for_status()
    return r.text


def http_post_text(url: str, data: dict[str, str]) -> str:
    import httpx

    r = httpx.post(url, data=data, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                                            "X-Requested-With": "XMLHttpRequest", "Referer": LISTINGS["RHP"]},
                   timeout=30, follow_redirects=True)
    r.raise_for_status()
    return r.text
