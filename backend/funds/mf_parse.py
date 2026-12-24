"""Read a fund house's monthly portfolio file, whatever its exact layout.

SEBI makes every AMC publish each scheme's month-end portfolio. The files differ (one sheet per scheme or one
long sheet, .xls / .xlsx / zip, sometimes an HTML table saved as .xls) but each scheme's table has an ISIN column,
the instrument name, quantity, market value and % of net assets. This reader finds those tables, the scheme name
above each, the portfolio date, and keeps Indian equity shares only (ISIN INE…01…).
"""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

EQUITY_ISIN = re.compile(r"^INE[A-Z0-9]{4}01[A-Z0-9]{2}[0-9]$")
MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
MON = r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
DATE_PATTERNS = [
    re.compile(r"(\d{1,2})(?:st|nd|rd|th)?[\s\-/.,]*" + MON + r"[\s\-/.,']*(\d{4}|\d{2})\b", re.I),
    re.compile(MON + r"[\s\-/.]*(\d{1,2})(?:st|nd|rd|th)?[,\s\-/.]+(\d{4})\b", re.I),
    re.compile(r"\b(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{4})\b"),
    re.compile(MON + r"[\s\-_,']*(\d{4})\b", re.I),  # "November 2026" (no day): month end
]

CATEGORIES = [  # (category, name patterns); first match wins
    ("Arbitrage", r"arbitrage"),
    ("Index / ETF", r"\betf\b|index fund|\bindex\b|nifty|sensex|fund of fund|\bfof\b|passive"),
    ("Hybrid", r"hybrid|balanced|equity savings|asset allocation|multi[\s-]?asset|dynamic asset|retirement|children"),
    ("Large & Mid Cap", r"large\s*(?:&|and)\s*mid"),
    ("Small Cap", r"small\s*-?\s*cap"),
    ("Mid Cap", r"mid\s*-?\s*cap|emerging (?:equit|business)"),
    ("Large Cap", r"large\s*-?\s*cap|blue\s*-?\s*chip|top\s*100|front\s*line|large\s*cap"),
    ("Flexi Cap", r"flexi\s*-?\s*cap"),
    ("Multi Cap", r"multi\s*-?\s*cap"),
    ("ELSS", r"\belss\b|tax\s*sav|long term equity|tax\s*plan|tax relief"),
    ("Focused", r"focus"),
    ("Value / Contra", r"\bvalue\b|contra|dividend yield"),
    ("Sectoral / Thematic", r"bank|financial serv|pharma|health|infra|tech|digital|consum|psu|manufactur|energy|power|"
                            r"thematic|sector|esg|innovation|business cycle|quant|momentum|special situation|"
                            r"transport|auto|defen|rural|mnc|commodit|natural resource|realty|housing|services"),
]
ACTIVE_EQUITY = ["Large Cap", "Mid Cap", "Small Cap", "Flexi Cap", "Large & Mid Cap", "Multi Cap", "Focused",
                 "Value / Contra", "ELSS", "Sectoral / Thematic", "Other equity"]


@dataclass
class Scheme:
    name: str
    category: str
    month: date | None
    rows: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class ParsedFile:
    amc: str | None
    month: date | None
    schemes: list[Scheme]
    warnings: list[str] = field(default_factory=list)


def month_end(d: date) -> date:
    nxt = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
    return nxt - timedelta(days=1)


AS_ON = re.compile(r"(?:as\s*on|as\s*at|ended|month\s*of|period\s*ended|portfolio\s*for)\s*[:\-]?\s*(.{0,40})", re.I)


def find_date(text: str) -> date | None:
    """The portfolio date in *text* (returned as that month's last day): a date after "as on", "ended" or
    "month of" first, else the first plausible date."""
    for m in AS_ON.finditer(text):
        d = _first_date(m.group(1))
        if d:
            return d
    return _first_date(text)


def _first_date(text: str) -> date | None:
    for i, rx in enumerate(DATE_PATTERNS):
        for m in rx.finditer(text):
            try:
                if i == 0:
                    d, mon, y = int(m.group(1)), MONTHS[m.group(2)[:3].lower()], int(m.group(3))
                elif i == 1:
                    mon, d, y = MONTHS[m.group(1)[:3].lower()], int(m.group(2)), int(m.group(3))
                elif i == 2:
                    d, mon, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
                else:
                    mon, y, d = MONTHS[m.group(1)[:3].lower()], int(m.group(2)), 1
                y = y + 2000 if y < 100 else y
                if 2000 <= y <= 2100 and 1 <= mon <= 12 and 1 <= d <= 31:
                    return month_end(date(y, mon, 1))
            except (ValueError, KeyError):
                continue
    return None


def category_of(name: str) -> str:
    low = name.lower()
    for cat, pat in CATEGORIES:
        if re.search(pat, low):
            return cat
    if re.search(r"liquid|overnight|money market|debt|bond|gilt|income|credit|duration|treasury|floater|"
                 r"corporate|banking and psu debt|savings fund|fixed term|fmp|interval", low):
        return "Debt"
    return "Other equity"


def _num(v: Any) -> float | None:
    if v is None:
        return None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return None if pd.isna(v) else float(v)
    s = str(v).strip().replace(",", "").replace("%", "").replace("₹", "")
    if s in ("", "-", "--", "nil", "NIL", "NA", "N.A.", "$0.00"):
        return None
    s = s[1:-1] if s.startswith("(") and s.endswith(")") else s  # accounting negatives
    try:
        return float(s)
    except ValueError:
        return None


def _cell(v: Any) -> str:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return ""
    if isinstance(v, (datetime, date, pd.Timestamp)):
        return v.strftime("%d %b %Y")
    return re.sub(r"\s+", " ", str(v)).strip()


def _header_row(rows: list[list[str]]) -> int | None:
    for i, cells in enumerate(rows[:60]):
        low = [c.lower() for c in cells]
        if any("isin" in c for c in low) and any(("%" in c or "net asset" in c or "nav" in c) for c in low):
            return i
    return None


def _columns(header: list[str]) -> dict[str, int]:
    low = [h.lower() for h in header]
    cols: dict[str, int] = {}

    def pick(key: str, tests: list) -> None:
        for test in tests:
            for i, h in enumerate(low):
                if i in cols.values() or not h:
                    continue
                if test(h):
                    cols[key] = i
                    return

    pick("isin", [lambda h: "isin" in h])
    pick("pct", [lambda h: ("%" in h or "percent" in h) and ("net" in h or "nav" in h or "aum" in h or "asset" in h),
                 lambda h: "%" in h])
    pick("value", [lambda h: "market" in h and "value" in h, lambda h: "fair value" in h,
                   lambda h: "value" in h and ("lakh" in h or "lac" in h or "crore" in h or "rs" in h or "₹" in h),
                   lambda h: "value" in h])
    pick("qty", [lambda h: "quantity" in h or h.startswith("qty") or "no. of shares" in h or "no of shares" in h,
                 lambda h: "units" in h or "shares" in h])
    pick("name", [lambda h: "name of the instrument" in h or "name of instrument" in h,
                  lambda h: "instrument" in h or "security" in h or "issuer" in h or "company" in h,
                  lambda h: "name" in h])
    pick("industry", [lambda h: "industry" in h or "sector" in h or "rating" in h])
    if "value" in cols:
        h = low[cols["value"]]
        cols["value_unit"] = 1 if "crore" in h or re.search(r"\bcr\b", h) else 0 if ("lakh" in h or "lac" in h) else 2
    return cols


NOISE = re.compile(r"\(.*?\)|monthly portfolio( statement)?( of)?|portfolio statement( of)?|portfolio of|"
                   r"statement of portfolio|scheme name\s*[:\-]?|name of (the )?scheme\s*[:\-]?|as on .*$|"
                   r"for the (month|period) ended.*$|\bas at\b.*$", re.I)


def _scheme_name(top: list[list[str]], sheet: str) -> str:
    cands = []
    for cells in top:
        for c in cells:
            low = c.lower()
            if not c or len(c) > 220:
                continue
            m = re.search(r"(?:scheme name|name of (?:the )?scheme)\s*[:\-]\s*(.+)", c, re.I)
            if m:
                return _tidy(m.group(1))
            if any(k in low for k in ("fund", "scheme", "etf", " plan")):
                rest = re.sub(r"mutual fund", "", low).strip(" -:,")
                if len(rest.split()) >= 2 and "asset management" not in low and "trustee" not in low:
                    cands.append(c)
    if cands:
        return _tidy(cands[0])
    return sheet


def _tidy(s: str) -> str:
    s = NOISE.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip(" -:,.")
    return s[:120] if s else "Unknown scheme"


def parse_table(rows: list[list[Any]], sheet: str = "") -> list[tuple[str, date | None, list[dict[str, Any]]]]:
    """Schemes in one sheet: a sheet can hold several scheme tables one under another."""
    text_rows = [[_cell(v) for v in r] for r in rows]
    out = []
    start = 0
    while start < len(text_rows):
        h = _header_row(text_rows[start:])
        if h is None:
            break
        h += start
        cols = _columns(text_rows[h])
        if "isin" not in cols:
            start = h + 1
            continue
        top = text_rows[max(start, h - 12):h]
        name = _scheme_name(top, sheet)
        when = find_date(" ".join(" ".join(r) for r in top)) or find_date(sheet)
        recs: list[dict[str, Any]] = []
        end = h + 1
        while end < len(text_rows):
            cells = text_rows[end]
            if end > h + 1 and _header_row([cells]) is not None:
                break  # the next scheme's table starts
            isin = cells[cols["isin"]].upper().strip() if cols["isin"] < len(cells) else ""
            if EQUITY_ISIN.match(isin):
                raw = rows[end]
                def val(key: str) -> Any:
                    i = cols.get(key)
                    return raw[i] if i is not None and i < len(raw) else None
                value = _num(val("value"))
                unit = cols.get("value_unit", 0)
                value_cr = None if value is None else value if unit == 1 else value / 100 if unit == 0 else value / 1e7
                recs.append({"isin": isin, "name": cells[cols["name"]] if "name" in cols and cols["name"] < len(cells) else "",
                             "quantity": _num(val("qty")), "value_cr": value_cr, "pct_nav": _num(val("pct"))})
            end += 1
        if recs:
            pcts = [r["pct_nav"] for r in recs if r["pct_nav"] is not None]
            if pcts and sum(pcts) <= 1.5 and max(pcts) <= 1.0:  # fractions (0.0523) -> percent (5.23)
                for r in recs:
                    r["pct_nav"] = None if r["pct_nav"] is None else round(r["pct_nav"] * 100, 4)
            out.append((name, when, _merge(recs)))
        start = end if end > h else h + 1
    return out


def _merge(recs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by: dict[str, dict[str, Any]] = {}
    for r in recs:
        if r["isin"] not in by:
            by[r["isin"]] = dict(r)
            continue
        b = by[r["isin"]]
        for k in ("quantity", "value_cr", "pct_nav"):
            if r[k] is not None:
                b[k] = (b[k] or 0) + r[k]
    return list(by.values())


def read_sheets(path: Path, data: bytes | None = None) -> list[tuple[str, list[list[Any]]]]:
    """Every sheet (or HTML table) of a portfolio file as rows of cells. Zips are opened member by member."""
    data = data if data is not None else Path(path).read_bytes()
    name = str(path)
    if data[:2] == b"PK":
        z = zipfile.ZipFile(io.BytesIO(data))
        if "xl/workbook.xml" in z.namelist():
            return _excel(io.BytesIO(data), "openpyxl")
        out = []
        for member in z.namelist():
            if member.lower().endswith((".xls", ".xlsx", ".xlsm", ".htm", ".html", ".csv")) and not member.startswith("__MACOSX"):
                out += [(f"{Path(member).stem}:{s}", r) for s, r in read_sheets(Path(member), z.read(member))]
        return out
    if data[:4] == b"\xd0\xcf\x11\xe0":
        return _excel(io.BytesIO(data), "xlrd")
    head = data[:2048].lstrip(b"\xef\xbb\xbf \r\n\t").lower()
    if head.startswith(b"<") or b"<table" in head:
        tables = pd.read_html(io.StringIO(data.decode("utf-8", "replace")), header=None)
        return [(f"table{i + 1}", t.astype(object).values.tolist()) for i, t in enumerate(tables)]
    if name.lower().endswith(".csv"):
        t = pd.read_csv(io.BytesIO(data), header=None, dtype=object)
        return [("csv", t.values.tolist())]
    return _excel(io.BytesIO(data), None)


def _excel(buf: io.BytesIO, engine: str | None) -> list[tuple[str, list[list[Any]]]]:
    sheets = pd.read_excel(buf, sheet_name=None, header=None, dtype=object, engine=engine)
    return [(str(name), df.values.tolist()) for name, df in sheets.items()]


def detect_amc(sheets: list[tuple[str, list[list[Any]]]], filename: str) -> str | None:
    for _, rows in sheets[:3]:
        for r in rows[:15]:
            for v in r:
                m = re.search(r"([A-Z][A-Za-z0-9&.\- ]{1,40}?)\s+Mutual\s+Fund", _cell(v))
                if m and "scheme" not in m.group(1).lower():
                    return m.group(1).strip() + " Mutual Fund"
    m = re.match(r"([A-Za-z]+)", Path(filename).stem)
    return m.group(1).upper() if m else None


def parse_file(path: Path, data: bytes | None = None, amc: str | None = None, month: date | None = None) -> ParsedFile:
    sheets = read_sheets(path, data)
    file_month = month or find_date(Path(path).stem.replace("_", " "))
    schemes: list[Scheme] = []
    seen: dict[str, Scheme] = {}
    for sheet, rows in sheets:
        for name, when, recs in parse_table(rows, sheet):
            cat = category_of(name)
            if cat == "Debt":
                continue
            key = name.lower()
            if key in seen:
                seen[key].rows = _merge(seen[key].rows + recs)
                continue
            s = Scheme(name=name, category=cat, month=when, rows=recs)
            seen[key] = s
            schemes.append(s)
    months = [s.month for s in schemes if s.month]
    common = max(set(months), key=months.count) if months else None
    final_month = file_month or common
    warnings = []
    if final_month is None:
        warnings.append("portfolio date not found in the file")
    for s in schemes:
        s.month = final_month or s.month
    return ParsedFile(amc=amc or detect_amc(sheets, str(path)), month=final_month, schemes=schemes, warnings=warnings)
