"""Holdings CSV: export every broker's holdings with their details in one file, and read such a file back.

Export: one row per broker holding (a stock held at both Zerodha and Angel One gives two rows), plus the bot's
latest price and analysis for reference.

Import: only broker, symbol and quantity are needed (avg_cost, exchange, isin and market are used when present);
every other column is ignored, so an exported file comes back unchanged and a hand-made one works too. Importing
replaces the holdings of each broker named in the file; brokers not in the file are left alone.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from backend.ingest.us_csv import TICKER_RE
from backend.models import IST, Holding

COLUMNS = [
    "broker", "market", "symbol", "exchange", "isin", "name", "sector",
    "quantity", "avg_cost", "invested", "last_price", "price_date", "current_value", "pnl", "pnl_pct",
    "short_view", "medium_view", "long_view", "technical_score", "fundamental_score", "news_score",
    "ai_verdict", "holdings_as_of",
]
MAX_BYTES = 2_000_000
BROKER_NAMES = {"zerodha": "Zerodha", "angelone": "Angel One", "us_csv": "US CSV", "manual": "Manual"}
BROKER_ALIASES = {
    "zerodha": "zerodha", "kite": "zerodha",
    "angelone": "angelone", "angel": "angelone", "angelbroking": "angelone", "smartapi": "angelone",
    "uscsv": "us_csv", "us": "us_csv",
    "": "manual", "manual": "manual",
}
ALIASES = {
    "broker": {"broker", "source", "account"},
    "market": {"market", "country"},
    "symbol": {"symbol", "tradingsymbol", "trading_symbol", "ticker", "stock", "scrip"},
    "exchange": {"exchange", "exch"},
    "isin": {"isin"},
    "quantity": {"quantity", "qty", "shares", "units"},
    "avg_cost": {"avg_cost", "average_cost", "avg_price", "average_price", "averageprice", "buy_price", "cost"},
}
IN_SYMBOL = re.compile(r"^[A-Z0-9&][A-Z0-9&\-.]{0,24}$")
ISIN = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def broker_label(source: str) -> str:
    return BROKER_NAMES.get(source, source.replace("_", " ").title())


def source_for(broker: str) -> str:
    """Internal source name for a broker as written in the file. Unknown brokers keep their own name."""
    key = re.sub(r"[^a-z0-9]", "", broker.strip().lower())
    if key in BROKER_ALIASES:
        return BROKER_ALIASES[key]
    return re.sub(r"[^a-z0-9]+", "_", broker.strip().lower()).strip("_")[:24] or "manual"


# ── export ───────────────────────────────────────────────────
def _text(v: Any) -> str:
    """A text cell that spreadsheet apps can't treat as a formula."""
    s = "" if v is None else str(v)
    return "'" + s if s.startswith(FORMULA_START) else s


def _num(v: Any, digits: int = 2) -> str:
    if v is None:
        return ""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return ""
    return str(int(f)) if f.is_integer() and digits >= 0 else f"{f:.{digits}f}"


def _qty(v: Any) -> str:
    if v is None:
        return ""
    f = float(v)
    return str(int(f)) if f.is_integer() else f"{f:.4f}".rstrip("0").rstrip(".")


def _ist(ts: Any) -> str:
    if not isinstance(ts, datetime):
        return ""
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(IST).strftime("%Y-%m-%d %H:%M")


def export_csv(rows: list[dict[str, Any]], prices: dict[str, tuple[Any, Any]], analyses: dict[str, dict]) -> bytes:
    """rows: one per (stock, broker) with symbol details; prices: symbol_id -> (last close, its date);
    analyses: symbol_id -> latest analysis. Returns UTF-8 CSV with a BOM, so Excel shows ₹ and names correctly."""
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(COLUMNS)
    for r in sorted(rows, key=lambda x: (x.get("market") or "", x.get("source") or "", x.get("symbol") or "")):
        sid = r["symbol_id"]
        close, close_date = prices.get(sid, (None, None))
        last = close if close is not None else r.get("last_price")
        qty, cost = r.get("quantity"), r.get("avg_cost")
        invested = qty * cost if qty is not None and cost is not None else None
        value = qty * last if qty is not None and last is not None else None
        pnl = value - invested if value is not None and invested is not None else None
        pnl_pct = pnl / invested * 100 if pnl is not None and invested else None
        a = analyses.get(sid) or {}
        views = a.get("views") or {}
        ai = a.get("engine_verdict") or a.get("last_deep_verdict") or ""
        w.writerow([
            broker_label(r["source"]), r.get("market") or "", _text(r.get("symbol")), r.get("exchange") or "",
            r.get("isin") or "", _text(r.get("name")), _text(r.get("sector")),
            _qty(qty), _num(cost), _num(invested),
            _num(last), str(close_date or ""), _num(value), _num(pnl), _num(pnl_pct),
            (views.get("short") or {}).get("view", ""), (views.get("medium") or {}).get("view", ""),
            (views.get("long") or {}).get("view", ""),
            _num(a.get("technical"), 0), _num(a.get("fundamental"), 0), _num(a.get("news"), 0),
            ai, _ist(r.get("updated_at")),
        ])
    return out.getvalue().encode("utf-8-sig")


# ── import ───────────────────────────────────────────────────
@dataclass
class ImportResult:
    holdings: dict[str, list[Holding]] = field(default_factory=dict)  # source -> holdings
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors and any(self.holdings.values())


def _decode(content: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252"):  # Excel on Windows may save in the local code page
        try:
            return content.decode(enc)
        except UnicodeDecodeError:
            continue
    return content.decode("utf-8", errors="replace")


def _number(raw: str) -> float:
    return float(re.sub(r"[,\s₹$]", "", raw.replace("Rs.", "").replace("INR", "")))


def parse_holdings_csv(content: bytes | str) -> ImportResult:
    res = ImportResult()
    if isinstance(content, bytes):
        if len(content) > MAX_BYTES:
            res.errors.append("File is larger than 2 MB")
            return res
        content = _decode(content)
    if not content.strip():
        res.errors.append("File is empty")
        return res
    first = content.lstrip().splitlines()[0]
    delim = max((",", ";", "\t"), key=first.count)  # Excel in some locales saves with ; or tabs
    reader = csv.reader(io.StringIO(content.lstrip()), delimiter=delim)
    header = next(reader)
    index: dict[str, int] = {}
    for i, name in enumerate(header):
        key = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")
        for fld, names in ALIASES.items():
            if key in names and fld not in index:
                index[fld] = i
    missing = [f for f in ("symbol", "quantity") if f not in index]
    if missing:
        res.errors.append(f"Missing column(s): {', '.join(missing)}. Needed: broker, symbol, quantity "
                          "(avg_cost, exchange, isin optional). Download a CSV from the Portfolio tab to see the format.")
        return res
    if "broker" not in index:
        res.notes.append("No broker column: rows are saved as 'Manual' holdings")

    seen: dict[tuple[str, str], int] = {}
    for line_no, row in enumerate(reader, start=2):
        if not any(c.strip() for c in row):
            continue

        def cell(name: str) -> str:
            i = index.get(name)
            v = row[i].strip() if i is not None and i < len(row) else ""
            return v[1:] if v.startswith("'") else v  # undo the export's formula guard

        broker = cell("broker")
        source = source_for(broker)
        market = (cell("market") or ("US" if source == "us_csv" else "IN")).upper()
        if market not in ("IN", "US"):
            res.errors.append(f"Row {line_no}: market must be IN or US, got '{cell('market')}'")
            continue
        raw_sym = cell("symbol").upper()
        exchange = cell("exchange").upper() or ("US" if market == "US" else "NSE")
        sym = raw_sym
        if market == "IN":
            sym = re.sub(r"^(NSE|BSE):", "", sym)
            if sym.endswith((".NS", ".BO")):
                exchange = "BSE" if sym.endswith(".BO") and not cell("exchange") else exchange
                sym = sym[:-3]
            sym = sym.removesuffix("-EQ")
            if exchange not in ("NSE", "BSE"):
                res.errors.append(f"Row {line_no}: exchange must be NSE or BSE for Indian stocks, got '{cell('exchange')}'")
                continue
            if not IN_SYMBOL.match(sym):
                res.errors.append(f"Row {line_no}: '{raw_sym or '(blank)'}' is not a valid NSE/BSE symbol")
                continue
        else:
            sym = sym.lstrip("$")
            if not TICKER_RE.match(sym):
                res.errors.append(f"Row {line_no}: '{raw_sym or '(blank)'}' is not a valid US ticker")
                continue
        try:
            qty = _number(cell("quantity"))
        except ValueError:
            res.errors.append(f"Row {line_no}: quantity '{cell('quantity')}' is not a number")
            continue
        if qty <= 0:
            res.errors.append(f"Row {line_no}: quantity must be above 0 (leave sold stocks out of the file)")
            continue
        cost = None
        if cell("avg_cost"):
            try:
                cost = _number(cell("avg_cost"))
            except ValueError:
                res.errors.append(f"Row {line_no}: avg_cost '{cell('avg_cost')}' is not a number")
                continue
            if cost < 0:
                res.errors.append(f"Row {line_no}: avg_cost cannot be negative")
                continue
        isin = cell("isin").upper()
        if isin and not ISIN.match(isin):
            res.notes.append(f"Row {line_no}: ISIN '{cell('isin')}' looks wrong; ignored")
            isin = ""
        h = Holding(market=market, symbol=sym, quantity=qty, avg_cost=cost, currency="INR" if market == "IN" else "USD",
                    source=source, exchange=exchange, isin=isin or None)
        key = (source, h.symbol_id)
        if key in seen:
            res.notes.append(f"Row {line_no}: {sym} is already on row {seen[key]} for {broker_label(source)}; "
                             "the quantities will be added together")
        else:
            seen[key] = line_no
        res.holdings.setdefault(source, []).append(h)

    if not res.errors and not any(res.holdings.values()):
        res.errors.append("No holdings found in the file")
    return res


def diff(current: list[dict[str, Any]], new: list[Holding]) -> dict[str, Any]:
    """What importing *new* would change for one broker, compared with its stored *current* rows."""
    cur = {r["symbol_id"]: r for r in current}
    qty: dict[str, float] = {}
    sym: dict[str, str] = {}
    for h in new:
        qty[h.symbol_id] = qty.get(h.symbol_id, 0) + h.quantity
        sym[h.symbol_id] = h.symbol
    added = sorted(sym[s] for s in qty if s not in cur)
    removed = sorted((cur[s].get("symbol") or s.split(":", 1)[-1]) for s in cur if s not in qty)
    changed = sorted(sym[s] for s in qty if s in cur and abs(float(cur[s]["quantity"]) - qty[s]) > 1e-9)
    return {"rows": len(qty), "current": len(cur), "added": added, "removed": removed, "quantity_changed": changed}
