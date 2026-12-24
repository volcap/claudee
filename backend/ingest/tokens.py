"""Daily broker tokens: Kite and Fyers lapse around 06:00 IST the next morning, Angel One at midnight IST."""

from __future__ import annotations

from datetime import datetime

from backend.models import IST, token_expiry
from backend.storage.db import Database


def valid_token(db: Database, provider: str, now: datetime | None = None) -> str | None:
    """The stored access token for *provider*, or None if missing or expired."""
    row = db.get_token(provider)
    if not row:
        return None
    created = row["created_at"]
    if created.tzinfo is None:
        created = created.replace(tzinfo=IST)
    now = now or datetime.now(IST)
    if now >= token_expiry(created, provider):
        return None
    return row["access_token"]


def token_status(db: Database, provider: str, now: datetime | None = None) -> dict:
    row = db.get_token(provider)
    if not row:
        return {"connected": False, "reason": "not logged in"}
    created = row["created_at"]
    if created.tzinfo is None:
        created = created.replace(tzinfo=IST)
    expiry = token_expiry(created, provider)
    now = now or datetime.now(IST)
    if now >= expiry:
        return {"connected": False, "reason": "login expired", "expired_at": expiry.isoformat()}
    return {"connected": True, "user_id": row.get("user_id"), "expires_at": expiry.isoformat()}
