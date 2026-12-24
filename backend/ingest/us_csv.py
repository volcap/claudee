"""US positions from a CSV file: symbol, quantity, avg_cost[, currency]."""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field

from backend.models import Holding

SOURCE = "us_csv"

# Accepted header names for each field (case-insensitive)
ALIASES = {
    "symbol": {"symbol", "ticker", "stock"},
    "quantity": {"quantity", "qty", "shares", "units"},
    "avg_cost": {"avg_cost", "average_cost", "avg_price", "average_price", "cost_per_share", "price_paid"},
    "currency": {"currency", "ccy"},
}
TICKER_RE = re.compile(r"^[A-Z][A-Z0-9]{0,5}([.\-][A-Z]{1,2})?$")
MAX_BYTES = 1_000_000


@dataclass
class CsvResult:
    holdings: list[Holding] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors and bool(self.holdings)


def parse_us_csv(content: bytes | str) -> CsvResult:
    result = CsvResult()
    if isinstance(content, bytes):
        if len(content) > MAX_BYTES:
            result.errors.append("File is larger than 1 MB")
            return result
        content = content.decode("utf-8-sig", errors="replace")

    reader = csv.reader(io.StringIO(content))
    try:
        header = next(reader)
    except StopIteration:
        result.errors.append("File is empty")
        return result

    index: dict[str, int] = {}
    for i, name in enumerate(header):
        key = name.strip().lower().replace(" ", "_")
        for field_name, names in ALIASES.items():
            if key in names and field_name not in index:
                index[field_name] = i
    missing = [f for f in ("symbol", "quantity") if f not in index]
    if missing:
        result.errors.append(f"Missing column(s): {', '.join(missing)}. Expected: symbol, quantity, avg_cost[, currency]")
        return result

    seen: dict[str, int] = {}
    for line_no, row in enumerate(reader, start=2):
        if not any(cell.strip() for cell in row):
            continue

        def cell(name: str) -> str:
            i = index.get(name)
            return row[i].strip() if i is not None and i < len(row) else ""

        sym = cell("symbol").upper().lstrip("$")
        if not TICKER_RE.match(sym):
            result.errors.append(f"Row {line_no}: '{cell('symbol')}' is not a valid US ticker")
            continue
        try:
            qty = float(cell("quantity").replace(",", ""))
        except ValueError:
            result.errors.append(f"Row {line_no}: quantity '{cell('quantity')}' is not a number")
            continue
        if qty <= 0:
            result.errors.append(f"Row {line_no}: quantity must be above 0")
            continue
        cost: float | None = None
        raw_cost = cell("avg_cost").replace(",", "").lstrip("$")
        if raw_cost:
            try:
                cost = float(raw_cost)
            except ValueError:
                result.errors.append(f"Row {line_no}: avg_cost '{cell('avg_cost')}' is not a number")
                continue
            if cost < 0:
                result.errors.append(f"Row {line_no}: avg_cost cannot be negative")
                continue
        currency = (cell("currency") or "USD").upper()
        if currency != "USD":
            result.errors.append(f"Row {line_no}: only USD positions are supported, got {currency}")
            continue
        if sym in seen:
            result.errors.append(f"Row {line_no}: {sym} already appears on row {seen[sym]}; combine the lots into one row")
            continue
        seen[sym] = line_no
        result.holdings.append(
            Holding(market="US", symbol=sym, quantity=qty, avg_cost=cost, currency="USD", source=SOURCE, exchange="US")
        )

    if not result.holdings and not result.errors:
        result.errors.append("No positions found in the file")
    return result
