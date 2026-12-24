"""Zerodha Kite Connect, Personal plan: daily login and holdings. No order functions are used anywhere."""

from __future__ import annotations

from typing import Any, Callable

from backend.ingest.tokens import valid_token
from backend.models import Holding
from backend.storage.db import Database

PROVIDER = "zerodha"


def _default_kite_factory(api_key: str) -> Any:
    from kiteconnect import KiteConnect

    return KiteConnect(api_key=api_key)


class ZerodhaClient:
    """Wraps KiteConnect. Only login, profile and holdings calls are made."""

    def __init__(self, api_key: str, api_secret: str, db: Database,
                 kite_factory: Callable[[str], Any] = _default_kite_factory):
        if not api_key or not api_secret:
            raise ValueError("KITE_API_KEY and KITE_API_SECRET must be set in .env")
        self.api_key = api_key
        self.api_secret = api_secret
        self.db = db
        self._kite_factory = kite_factory

    def login_url(self) -> str:
        return self._kite_factory(self.api_key).login_url()

    def complete_login(self, request_token: str) -> str:
        """Exchange the request_token from the redirect for an access token and store it for today."""
        kite = self._kite_factory(self.api_key)
        session = kite.generate_session(request_token, api_secret=self.api_secret)
        token = session["access_token"]
        self.db.save_token(PROVIDER, token, user_id=session.get("user_id"))
        return token

    def is_connected(self) -> bool:
        return valid_token(self.db, PROVIDER) is not None

    def fetch_holdings(self) -> list[Holding]:
        token = valid_token(self.db, PROVIDER)
        if not token:
            raise PermissionError("Zerodha login needed: today's token is missing or expired")
        kite = self._kite_factory(self.api_key)
        kite.set_access_token(token)
        return parse_holdings(kite.holdings())


def parse_holdings(rows: list[dict[str, Any]]) -> list[Holding]:
    """Turn Kite holdings rows into Holdings. Unsettled T+1 shares count as held."""
    out: list[Holding] = []
    for r in rows or []:
        qty = float(r.get("quantity") or 0) + float(r.get("t1_quantity") or 0)
        if qty <= 0:
            continue
        symbol = str(r.get("tradingsymbol") or "").strip()
        if not symbol:
            continue
        out.append(
            Holding(
                market="IN",
                symbol=symbol,
                quantity=qty,
                avg_cost=_num(r.get("average_price")),
                currency="INR",
                source=PROVIDER,
                exchange=str(r.get("exchange") or "NSE").upper(),
                isin=r.get("isin") or None,
                last_price=_num(r.get("last_price")),
            )
        )
    return out


def _num(v: Any) -> float | None:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None
