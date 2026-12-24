"""Download an offer document (DRHP / RHP / abridged prospectus) and pull out its key sections as text.

A DRHP runs 300-600 pages, far more than the free AI quota can read at once. Indian offer documents follow the
same SEBI (ICDR) layout, so the sections an IPO decision needs are found by their standard headings and each is
capped to a size budget (about 100k characters in all).
"""

from __future__ import annotations

import hashlib
import logging
import re
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse

log = logging.getLogger(__name__)
MAX_BYTES = 120 * 1024 * 1024
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"

# (key, label, heading patterns, character budget). Order = the usual order in the document.
SECTIONS: list[tuple[str, str, tuple[str, ...], int]] = [
    ("summary", "Offer document summary", ("OFFER DOCUMENT SUMMARY", "SUMMARY OF THE OFFER DOCUMENT", "SUMMARY OF OFFER DOCUMENT",
                                           "SUMMARY OF THE ISSUE DOCUMENT", "ISSUE DOCUMENT SUMMARY"), 14000),
    ("risks", "Risk factors", ("RISK FACTORS",), 14000),
    ("offer", "The offer", ("THE OFFER", "THE ISSUE"), 3000),
    ("financial_summary", "Summary of financial information", ("SUMMARY OF FINANCIAL INFORMATION", "SUMMARY FINANCIAL INFORMATION",
                                                              "SUMMARY OF RESTATED", "SUMMARY OF FINANCIAL STATEMENTS"), 6000),
    ("capital", "Capital structure", ("CAPITAL STRUCTURE",), 5000),
    ("objects", "Objects of the offer", ("OBJECTS OF THE OFFER", "OBJECTS OF THE ISSUE", "OBJECT OF THE OFFER", "OBJECT OF THE ISSUE"), 9000),
    ("valuation", "Basis for offer price", ("BASIS FOR OFFER PRICE", "BASIS FOR THE OFFER PRICE", "BASIS FOR ISSUE PRICE",
                                            "BASIS OF OFFER PRICE", "BASIS FOR THE ISSUE PRICE"), 10000),
    ("industry", "Industry overview", ("INDUSTRY OVERVIEW",), 6000),
    ("business", "Our business", ("OUR BUSINESS", "BUSINESS OVERVIEW"), 12000),
    ("management", "Our management", ("OUR MANAGEMENT",), 3000),
    ("promoters", "Promoters", ("OUR PROMOTERS AND PROMOTER GROUP", "OUR PROMOTER AND PROMOTER GROUP", "OUR PROMOTERS"), 4000),
    ("mdna", "Management's discussion and analysis", ("MANAGEMENT'S DISCUSSION AND ANALYSIS", "MANAGEMENTS DISCUSSION AND ANALYSIS",
                                                      "MANAGEMENT DISCUSSION AND ANALYSIS"), 12000),
    ("indebtedness", "Financial indebtedness", ("FINANCIAL INDEBTEDNESS",), 3000),
    ("litigation", "Outstanding litigation", ("OUTSTANDING LITIGATION",), 5000),
]
LABELS = {k: label for k, label, _, _ in SECTIONS}
FALLBACK_CHARS = 90000

Downloader = Callable[[str, Path], Path]


def unwrap(url: str) -> str:
    """SEBI's viewer links (…/web/?file=<pdf>) point at the real PDF in their query string."""
    q = parse_qs(urlparse(url).query)
    if "file" in q and q["file"][0].lower().endswith(".pdf"):
        return unquote(q["file"][0])
    return url


class NotAPdf(ValueError):
    def __init__(self, url: str, page: str):
        super().__init__(f"{url} is a web page, not a PDF")
        self.page = page


def download_pdf(url: str, dest_dir: Path) -> Path:
    """Download a PDF (cached by URL). Raises NotAPdf, carrying the page text, when the link is a web page."""
    import httpx

    url = unwrap(url)
    dest_dir.mkdir(parents=True, exist_ok=True)
    path = dest_dir / (hashlib.sha1(url.encode()).hexdigest()[:16] + ".pdf")
    if path.exists() and path.stat().st_size > 1000:
        return path
    tmp = path.with_suffix(".part")
    try:
        with httpx.stream("GET", url, headers={"User-Agent": UA}, timeout=httpx.Timeout(60.0, read=60.0),
                          follow_redirects=True) as r:
            if r.status_code >= 400:
                raise ValueError(f"the site answered {r.status_code} for {url}")
            chunks = r.iter_bytes(1 << 16)
            first = b""
            for c in chunks:  # first non-empty chunk tells a PDF from a web page
                first += c
                if len(first) >= 1024:
                    break
            if b"%PDF-" not in first[:1024]:
                rest = [first]
                total = len(first)
                for c in chunks:
                    rest.append(c)
                    total += len(c)
                    if total > 3_000_000:
                        break
                raise NotAPdf(url, b"".join(rest).decode("utf-8", "replace"))
            with open(tmp, "wb") as f:
                f.write(first)
                size = len(first)
                for chunk in chunks:
                    size += len(chunk)
                    if size > MAX_BYTES:
                        raise ValueError("document is larger than 120 MB")
                    f.write(chunk)
        tmp.replace(path)  # the file is closed here (Windows can't rename or delete an open file)
        return path
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def pdf_links(page: str, base: str) -> list[dict[str, str]]:
    """PDF links on a web page, best first: SEBI's main offer document, then RHP / DRHP / prospectus links."""
    import html as html_mod
    from urllib.parse import urljoin

    from backend.ipo import sebi

    if "sebi.gov.in" in base:
        docs = sebi.parse_filing(page)
        if docs:
            return [{"kind": "main" if d["kind"] == "main" else d["kind"], "url": d["url"]} for d in docs]
    out, seen = [], set()
    text = html_mod.unescape(page)
    for m in re.finditer(r"""(?:href|src|file)=["']?([^"'<>\s]+?\.pdf)""", text, re.I):
        u = urljoin(base, unwrap(urljoin(base, m.group(1))))
        if u in seen:
            continue
        seen.add(u)
        name = u.lower()
        kind = ("Abridged" if "abridg" in name or "_ap_" in name or "-ap_" in name else
                "main" if any(k in name for k in ("rhp", "drhp", "prospectus", "offer")) else "Document")
        out.append({"kind": kind, "url": u})
    return sorted(out, key=lambda d: {"main": 0, "Document": 1, "Abridged": 2}.get(d["kind"], 3))


def fetch_document(url: str, dest_dir: Path, download: "Downloader" = download_pdf) -> tuple[Path, str | None, str]:
    """Download the offer document behind *url*. A web page (e.g. SEBI's filing page) is followed one step to the
    PDF it links. Returns (pdf path, abridged prospectus URL if seen, the PDF's URL)."""
    try:
        return download(url, dest_dir), None, url
    except NotAPdf as e:
        links = pdf_links(e.page, unwrap(url))
        main = next((d["url"] for d in links if d["kind"] in ("main", "Document")), None)
        abridged = next((d["url"] for d in links if d["kind"] == "Abridged"), None)
        if not main and abridged:
            main, abridged = abridged, None
        if not main:
            raise ValueError("That link is a web page with no PDF on it. Paste the PDF's own link, or upload the PDF.") from e
        return download(main, dest_dir), abridged, main


def read_pages(path: Path, max_pages: int = 900) -> list[str]:
    try:
        from pypdf import PdfReader
    except ImportError as e:
        raise RuntimeError("Reading PDFs needs the pypdf package: run  pip install -e .  (or pip install pypdf)") from e
    reader = PdfReader(str(path))
    if reader.is_encrypted:
        try:
            reader.decrypt("")
        except Exception as e:  # noqa: BLE001
            raise ValueError("the PDF is password-protected") from e
    pages = []
    for page in reader.pages[:max_pages]:
        try:
            pages.append(page.extract_text() or "")
        except Exception:  # noqa: BLE001 - a broken page shouldn't lose the document
            pages.append("")
    return pages


def _norm(line: str) -> str:
    s = line.upper().replace("’", "'").replace("‘", "'")
    s = re.sub(r"^SECTION\s+[IVXL0-9]+\s*[-–—:.]*\s*", "", s.strip())
    return re.sub(r"\s+", " ", re.sub(r"[^A-Z0-9' ]", " ", s)).strip()


def _heading_hits(page: str, top_lines: int | None) -> set[str]:
    lines = [ln for ln in page.splitlines() if ln.strip()]
    lines = lines[:top_lines] if top_lines else lines
    hits = set()
    for ln in lines:
        n = _norm(ln)
        if not n or len(n) > 90:
            continue
        for key, _, pats, _ in SECTIONS:
            if any(n == p or n.startswith(p + " ") and len(n) <= len(p) + 40 for p in pats):
                hits.add(key)
    return hits


def split_sections(pages: list[str]) -> dict[str, str]:
    """Key sections by their standard headings. Falls back to the start of the document if few are found."""
    starts: dict[str, int] = {}
    for i, page in enumerate(pages):
        if len(_heading_hits(page, None)) >= 4:  # table of contents (or similar index page)
            continue
        for key in _heading_hits(page, 8):
            starts.setdefault(key, i)
    order = sorted(starts.items(), key=lambda kv: kv[1])
    out: dict[str, str] = {}
    budgets = {k: b for k, _, _, b in SECTIONS}
    for n, (key, start) in enumerate(order):
        end = order[n + 1][1] if n + 1 < len(order) else min(len(pages), start + 40)
        end = max(end, start + 1)
        text = clean("\n".join(pages[start:end]))
        out[key] = text[:budgets[key]]
    if len(out) < 3:
        out = {"document": clean("\n".join(pages))[:FALLBACK_CHARS]}
    return out


def clean(text: str) -> str:
    lines = []
    for ln in text.splitlines():
        s = ln.strip()
        if not s or re.fullmatch(r"(page\s*)?\d{1,4}", s, re.I):
            continue
        lines.append(re.sub(r"[ \t]+", " ", s))
    return "\n".join(lines)


def prepare(main_url: str | None, data_dir: Path, abridged_url: str | None = None, upload: Path | None = None,
            download: Downloader = download_pdf) -> dict[str, Any]:
    """Download (or take the uploaded) document and return its key sections plus page counts."""
    if upload is None and not main_url:
        raise ValueError("no document: find it on SEBI, paste a link, or upload the PDF")
    used_url = main_url
    if upload is not None:
        path = upload
    else:
        path, found_abridged, used_url = fetch_document(main_url, data_dir, download)
        abridged_url = abridged_url or found_abridged
    pages = read_pages(path)
    if sum(len(p.strip()) for p in pages) < 300:
        raise ValueError("no text could be read from the PDF (it may be a scanned image)")
    sections = split_sections(pages)
    notes = []
    if abridged_url:
        try:
            ab = read_pages(fetch_document(abridged_url, data_dir, download)[0], max_pages=60)
            sections["abridged"] = clean("\n".join(ab))[:20000]
        except Exception as e:  # noqa: BLE001 - the abridged prospectus is a bonus
            notes.append(f"abridged prospectus skipped: {e}")
    return {"sections": sections, "pages": len(pages), "found": [k for k in sections], "notes": notes,
            "chars": sum(len(v) for v in sections.values()), "url": used_url, "abridged": abridged_url}
