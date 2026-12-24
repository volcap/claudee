"""IPO list and details from NSE's public website data (free; needs a browser-like session with cookies).

NSE does not document these endpoints, so every field is read defensively: several names are tried for each
value and anything missing stays empty.
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime
from typing import Any, Callable

log = logging.getLogger(__name__)

BASE = "https://www.nseindia.com"
CURRENT = "/api/ipo-current-issue"
UPCOMING = "/api/all-upcoming-issues?category=ipo"
DETAIL = "/api/ipo-detail?symbol={symbol}&series={series}"
CATEGORY = "/api/ipo-active-category?symbol={symbol}"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0 Safari/537.36")

JsonFetcher = Callable[[str], Any]


class NseSession:
    """A cookie-carrying session: NSE refuses API calls that didn't load a page first."""

    def __init__(self, timeout: float = 15.0):
        import httpx

        self.client = httpx.Client(follow_redirects=True, timeout=timeout, headers={
            "User-Agent": UA, "Accept": "application/json, text/plain, */*", "Accept-Language": "en-IN,en;q=0.9",
            "Referer": f"{BASE}/market-data/all-upcoming-issues-ipo"})
        self._warm = False

    def get_json(self, path: str, _retry: bool = True) -> Any:
        if not self._warm:
            for page in ("/", "/market-data/all-upcoming-issues-ipo"):
                try:
                    self.client.get(BASE + page, headers={"Accept": "text/html,*/*"})
                except Exception as e:  # noqa: BLE001 - the API call below reports the real problem
                    log.debug("NSE warm-up %s failed: %s", page, e)
            self._warm = True
        r = self.client.get(BASE + path)
        if r.status_code in (401, 403) and _retry:  # cookies expired: warm up once more
            self._warm = False
            self.client.cookies.clear()
            return self.get_json(path, _retry=False)
        r.raise_for_status()
        return r.json()

    def close(self) -> None:
        self.client.close()


# ── parsing helpers ──────────────────────────────────────────
def first(d: dict[str, Any], *keys: str) -> Any:
    lower = {k.lower(): v for k, v in d.items()}
    for k in keys:
        v = lower.get(k.lower())
        if v not in (None, "", "-", "NA", "N.A.", "null"):
            return v
    return None


def parse_date(v: Any) -> date | None:
    if v in (None, ""):
        return None
    if isinstance(v, date):
        return v if not isinstance(v, datetime) else v.date()
    s = str(v).strip().split(" ")[0] if re.match(r"^\d{4}-\d{2}-\d{2}", str(v)) else str(v).strip()
    for fmt in ("%d-%b-%Y", "%d-%B-%Y", "%Y-%m-%d", "%d %b %Y", "%d/%m/%Y", "%d-%m-%Y", "%b %d, %Y", "%d-%b-%y"):
        try:
            return datetime.strptime(s.title() if "%b" in fmt or "%B" in fmt else s, fmt).date()
        except ValueError:
            continue
    return None


def numbers(v: Any) -> list[float]:
    if v is None:
        return []
    if isinstance(v, (int, float)):
        return [float(v)]
    return [float(x.replace(",", "")) for x in re.findall(r"\d[\d,]*(?:\.\d+)?", str(v))]


def parse_price(v: Any) -> tuple[float | None, float | None]:
    nums = [n for n in numbers(v) if n > 0]
    if not nums:
        return None, None
    return min(nums), max(nums)


def to_float(v: Any) -> float | None:
    nums = numbers(v)
    return nums[0] if nums else None


def board_of(series: Any, raw: dict[str, Any]) -> str:
    s = f"{series or ''} {first(raw, 'securityType', 'issueType', 'type') or ''}".upper()
    return "SME" if "SME" in s or re.search(r"\b(SM|ST)\b", s) else "Mainboard"


def status_of(raw_status: Any, open_d: date | None, close_d: date | None, today: date) -> str:
    s = str(raw_status or "").lower()
    if open_d and close_d:
        if today < open_d:
            return "upcoming"
        if open_d <= today <= close_d:
            return "open"
        return "closed"
    if any(w in s for w in ("active", "open", "live")):
        return "open"
    if any(w in s for w in ("forthcoming", "upcoming")):
        return "upcoming"
    return "closed" if "close" in s else "upcoming"


def normalize(raw: dict[str, Any], today: date) -> dict[str, Any] | None:
    company = first(raw, "companyName", "company", "name", "issuerName", "companyname")
    if not company:
        return None
    symbol = first(raw, "symbol")
    series = first(raw, "series", "securityType")
    board = board_of(series, raw)
    open_d = parse_date(first(raw, "issueStartDate", "startDate", "bidStartDate", "openDate", "ipoStartDate"))
    close_d = parse_date(first(raw, "issueEndDate", "endDate", "bidEndDate", "closeDate", "ipoEndDate"))
    lo, hi = parse_price(first(raw, "issuePrice", "priceBand", "priceRange", "price", "offerPrice"))
    lot = to_float(first(raw, "lotSize", "marketLot", "minBidQuantity", "minBidQty", "bidLot", "minimumBidQuantity"))
    size_raw = first(raw, "issueSize", "issueSizeCr", "issue_size", "totalIssueSize")
    size_cr = None
    if size_raw is not None:
        n = to_float(size_raw)
        if n is not None:
            if "cr" in str(size_raw).lower() or n < 100000:  # already in crore
                size_cr = n
            elif hi:  # a share count: value it at the upper price
                size_cr = round(n * hi / 1e7, 2)
    times = to_float(first(raw, "noOfTime", "noOfTimes", "subscription", "timesSubscribed", "totalSubscription"))
    sid_part = re.sub(r"[^A-Z0-9]", "", str(symbol or company).upper())[:30]
    return {
        "ipo_id": f"{sid_part}-{'SME' if board == 'SME' else 'EQ'}",
        "symbol": symbol, "company": str(company).strip(), "board": board,
        "status": status_of(first(raw, "status", "issueStatus"), open_d, close_d, today),
        "open_date": open_d, "close_date": close_d, "price_low": lo, "price_high": hi,
        "lot_size": int(lot) if lot else None, "issue_size_cr": size_cr,
        "subscription": {"total": times} if times is not None else {},
        "details": {"series": series, "raw": {k: v for k, v in raw.items() if isinstance(v, (str, int, float)) and len(str(v)) < 300}},
    }


def walk(obj: Any, path: str = ""):
    """Yield (key path, value) for every scalar in nested JSON."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from walk(v, f"{path}.{k}" if path else str(k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from walk(v, f"{path}[{i}]")
    else:
        yield path, obj


CATEGORY_NAMES = (("qualified", "qib"), ("qib", "qib"), ("non institutional", "nii"), ("non-institutional", "nii"),
                  ("nii", "nii"), ("hni", "nii"), ("retail", "retail"), ("rii", "retail"), ("employee", "employee"),
                  ("shareholder", "shareholder"), ("total", "total"))


def parse_categories(obj: Any) -> dict[str, float]:
    """Subscription times per investor category from any list of {category, times} records."""
    out: dict[str, float] = {}

    def visit(o: Any) -> None:
        if isinstance(o, list):
            for item in o:
                visit(item)
        elif isinstance(o, dict):
            cat = first(o, "category", "categoryName", "investorCategory", "cat")
            times = first(o, "noOfTime", "noOfTimes", "noOfTotalMeant", "subscription", "timesSubscribed", "noOfTimesSubscribed")
            if cat and times is not None:
                name = str(cat).lower()
                for needle, key in CATEGORY_NAMES:
                    if needle in name:
                        t = to_float(times)
                        if t is not None and key not in out:
                            out[key] = t
                        break
            for v in o.values():
                if isinstance(v, (list, dict)):
                    visit(v)

    visit(obj)
    return out


def parse_detail(raw: Any) -> dict[str, Any]:
    """Pull the useful bits out of NSE's IPO detail JSON, whatever its exact shape."""
    out: dict[str, Any] = {"documents": []}
    seen = set()
    for path, v in walk(raw):
        if not isinstance(v, (str, int, float)):
            continue
        key = path.rsplit(".", 1)[-1].lower()
        sv = str(v)
        m = re.search(r"https?://[^\s\"'<>]+\.pdf", sv, re.IGNORECASE)
        if m and m.group(0) not in seen:
            seen.add(m.group(0))
            label = path.lower()
            kind = ("RHP" if "rhp" in label and "drhp" not in label else "DRHP" if "drhp" in label else
                    "Abridged" if "abridg" in label else "Anchor" if "anchor" in label else "Document")
            out["documents"].append({"kind": kind, "url": m.group(0), "label": path})
        if key in ("lotsize", "marketlot", "minbidquantity", "minbidqty", "bidlot") and "lot_size" not in out:
            n = to_float(v)
            if n:
                out["lot_size"] = int(n)
        elif key in ("facevalue", "face_value") and "face_value" not in out:
            out["face_value"] = to_float(v)
        elif "registrar" in key and "registrar" not in out and not m:
            out["registrar"] = sv[:120]
        elif ("leadmanager" in key or "brlm" in key or "bookrunning" in key) and "lead_managers" not in out and not m:
            out["lead_managers"] = sv[:300]
        elif key in ("issuetype", "typeofissue") and "issue_type" not in out:
            out["issue_type"] = sv[:60]
        elif key in ("isin",) and "isin" not in out:
            out["isin"] = sv[:20]
        elif ("listingdate" in key or "tentativelisting" in key) and "listing_date" not in out:
            d = parse_date(v)
            if d:
                out["listing_date"] = d.isoformat()
    cats = parse_categories(raw)
    if cats:
        out["subscription"] = cats
    return out


def fetch_ipos(get_json: JsonFetcher, today: date) -> tuple[list[dict[str, Any]], list[str]]:
    """Open and upcoming IPOs (mainboard and SME) listed on NSE."""
    rows: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for path in (CURRENT, UPCOMING):
        try:
            data = get_json(path)
        except Exception as e:  # noqa: BLE001 - one list failing shouldn't lose the other
            errors.append(f"NSE {path.split('?')[0].rsplit('/', 1)[-1]}: {e}")
            continue
        items = data if isinstance(data, list) else (data or {}).get("data") or []
        for raw in items:
            if not isinstance(raw, dict):
                continue
            ipo = normalize(raw, today)
            if ipo and ipo["ipo_id"] not in rows:
                rows[ipo["ipo_id"]] = ipo
    return list(rows.values()), errors


def fetch_detail(get_json: JsonFetcher, ipo: dict[str, Any]) -> dict[str, Any]:
    if not ipo.get("symbol"):
        return {}
    series = (ipo.get("details") or {}).get("series") or ("SME" if ipo["board"] == "SME" else "EQ")
    out: dict[str, Any] = {}
    try:
        out = parse_detail(get_json(DETAIL.format(symbol=ipo["symbol"], series=series)))
    except Exception as e:  # noqa: BLE001
        out["detail_error"] = str(e)[:200]
    if ipo["status"] in ("open", "closed"):
        try:
            cats = parse_categories(get_json(CATEGORY.format(symbol=ipo["symbol"])))
            if cats:
                out["subscription"] = {**out.get("subscription", {}), **cats}
        except Exception as e:  # noqa: BLE001
            out.setdefault("detail_error", str(e)[:200])
    return out
