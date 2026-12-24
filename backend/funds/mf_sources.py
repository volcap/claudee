"""Where monthly fund portfolios come from: fund-house websites (auto-download), an inbox folder, uploads.
Also each scheme's official SEBI category, from AMFI's NAV file.

Most fund houses build their download pages with JavaScript, which a plain download can't read. The ones in
config/mf_sources.yaml publish ordinary links with predictable names; more can be added there without code
(a page to scan and a regex for the file names, and/or a URL template by month end).
"""

from __future__ import annotations

import logging
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin

import yaml

from backend.funds.mf_parse import find_date, month_end

log = logging.getLogger(__name__)
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
AMFI_NAV = "https://portal.amfiindia.com/spages/NAVAll.txt"
MONTH_NAMES = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
               "November", "December"]

TextFetcher = Callable[[str], str]
BytesFetcher = Callable[[str], bytes]


def http_text(url: str) -> str:
    import httpx

    r = httpx.get(url, headers={"User-Agent": UA}, timeout=30, follow_redirects=True)
    r.raise_for_status()
    return r.text


def http_bytes(url: str) -> bytes:
    import httpx

    r = httpx.get(url, headers={"User-Agent": UA}, timeout=120, follow_redirects=True)
    r.raise_for_status()
    if len(r.content) > 150 * 1024 * 1024:
        raise ValueError("file larger than 150 MB")
    return r.content


def load_sources(config_dir: Path) -> list[dict[str, Any]]:
    path = Path(config_dir) / "mf_sources.yaml"
    if not path.exists():
        return []
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return [s for s in data.get("sources", []) if s.get("enabled", True)]


def recent_month_ends(today: date, n: int = 3) -> list[date]:
    """The last *n* month ends before today (portfolios are published by the 10th of the next month)."""
    out, d = [], date(today.year, today.month, 1) - timedelta(days=1)
    while len(out) < n:
        out.append(d)
        d = date(d.year, d.month, 1) - timedelta(days=1)
    return out


def template_urls(template: str, m: date) -> list[str]:
    """Fill a URL template for a month end: {yyyy} {yy} {mm} {dd} {Month} {Mon} {MON} {month}."""
    fields = {"yyyy": f"{m.year}", "yy": f"{m.year % 100:02d}", "mm": f"{m.month:02d}", "dd": f"{m.day:02d}",
              "d": str(m.day), "Month": MONTH_NAMES[m.month - 1], "Mon": MONTH_NAMES[m.month - 1][:3],
              "MON": MONTH_NAMES[m.month - 1][:3].upper(), "month": MONTH_NAMES[m.month - 1].lower()}
    try:
        return [template.format(**fields)]
    except (KeyError, IndexError):
        return []


def discover(source: dict[str, Any], fetch_text: TextFetcher, today: date, months: int = 3) -> tuple[list[tuple[date, list[str]]], list[str]]:
    """(month end, candidate URLs) for the source's latest monthly files: links found on its page first, then
    its URL templates (several, e.g. .xls and .xlsx, are tried in order)."""
    found: dict[date, list[str]] = {}
    notes: list[str] = []
    rx = re.compile(source["link_regex"], re.I) if source.get("link_regex") else None
    if source.get("page") and rx:
        try:
            page = fetch_text(source["page"])
            for m in re.finditer(r"""href\s*=\s*["']([^"'<>]+)["']""", page, re.I):
                href = m.group(1).replace("&amp;", "&")
                name = href.split("?")[0].rsplit("/", 1)[-1]
                if not rx.search(name):
                    continue
                when = find_date(re.sub(r"[_\-]", " ", name))
                if when:
                    found.setdefault(when, []).append(urljoin(source["page"], href))
        except Exception as e:  # noqa: BLE001 - fall back to the templates
            notes.append(f"page not readable: {e}")
    for m in recent_month_ends(today, months):
        for t in source.get("url_templates", []):
            for u in template_urls(t, m):
                if u not in found.get(m, []):
                    found.setdefault(m, []).append(u)
    latest = sorted(found.items(), reverse=True)[:months]
    return latest, notes


# ── official scheme categories (AMFI) ────────────────────────
AMFI_TO_CATEGORY = [
    ("large & mid cap", "Large & Mid Cap"), ("large cap", "Large Cap"), ("mid cap", "Mid Cap"),
    ("small cap", "Small Cap"), ("flexi cap", "Flexi Cap"), ("multi cap", "Multi Cap"), ("focused", "Focused"),
    ("value fund", "Value / Contra"), ("contra", "Value / Contra"), ("dividend yield", "Value / Contra"),
    ("elss", "ELSS"), ("sectoral", "Sectoral / Thematic"), ("thematic", "Sectoral / Thematic"),
    ("arbitrage", "Arbitrage"), ("index fund", "Index / ETF"), ("etf", "Index / ETF"), ("fof", "Index / ETF"),
    ("fund of fund", "Index / ETF"), ("hybrid", "Hybrid"), ("solution oriented", "Hybrid"), ("debt", "Debt"),
    ("income", "Debt"), ("liquid", "Debt"), ("gilt", "Debt"), ("money market", "Debt"), ("overnight", "Debt"),
]
PLAN_WORDS = re.compile(r"\b(direct|regular|plan|growth|idcw|dividend|payout|reinvestment|reinvest|option|bonus|"
                        r"monthly|quarterly|annual|half yearly|weekly|daily|retail|institutional|super|series|"
                        r"the|of|scheme|fund|formerly known as.*)\b")


def norm_scheme(name: str) -> str:
    s = re.sub(r"\(.*?\)", " ", name.lower())
    s = s.replace("&", " and ")
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    s = PLAN_WORDS.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


def parse_amfi_nav(text: str) -> dict[str, str]:
    """normalised scheme name -> our category, from AMFI's NAVAll.txt (categories are section headers)."""
    out: dict[str, str] = {}
    current = None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        m = re.match(r"^(?:open|close|interval)[^()]*\((.+)\)\s*$", line, re.I)
        if m:
            label = m.group(1).lower()
            current = next((cat for key, cat in AMFI_TO_CATEGORY if key in label), "Other equity" if "equity" in label else None)
            continue
        if current and line.count(";") >= 4:
            parts = line.split(";")
            key = norm_scheme(parts[3])
            if key and key not in out:
                out[key] = current
    return out


def amfi_category(name: str, table: dict[str, str]) -> str | None:
    key = norm_scheme(name)
    if not key or not table:
        return None
    if key in table:
        return table[key]
    words = set(key.split())
    best, score = None, 0.0
    for k, cat in table.items():
        kw = set(k.split())
        if not kw:
            continue
        j = len(words & kw) / len(words | kw)
        if j > score:
            best, score = cat, j
    return best if score >= 0.75 else None
