"""Angel One SmartAPI: daily login, holdings and daily candles. Only these read-only endpoints are ever called
(login, holdings, historical candles); no order, position-conversion or fund-transfer endpoint exists here, and the
HTTP layer refuses any other address.

Login needs the client code, the account PIN and a 6-digit TOTP. With ANGEL_TOTP_SECRET in .env (the text shown
under the QR code on smartapi.angelbroking.com/enable-totp) the bot makes the TOTP itself and logs in when needed;
without it you type the code from your authenticator app on the Settings tab once a day.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import socket
import struct
import time
import uuid
from typing import Any, Callable

from backend.ingest.tokens import valid_token
from backend.models import Holding
from backend.storage.db import Database

PROVIDER = "angelone"
BASE = "https://apiconnect.angelbroking.com"
LOGIN = "/rest/auth/angelbroking/user/v1/loginByPassword"
HOLDINGS = "/rest/secure/angelbroking/portfolio/v1/getAllHolding"
HOLDINGS_OLD = "/rest/secure/angelbroking/portfolio/v1/getHolding"
CANDLES = "/rest/secure/angelbroking/historical/v1/getCandleData"
ALLOWED_PATHS = (LOGIN, HOLDINGS, HOLDINGS_OLD, CANDLES)
POST_PATHS = (LOGIN, CANDLES)
SESSION_ERRORS = ("AB1010", "AG8001", "AG8002")
FALLBACK_PUBLIC_IP = "106.193.147.98"  # the official SDK's fallback when the public IP can't be looked up

Poster = Callable[[str, dict[str, str], dict[str, Any] | None], dict[str, Any]]


def totp(secret: str, at: float | None = None, digits: int = 6, step: int = 30) -> str:
    """RFC 6238 time-based one-time password (what authenticator apps show) from a base32 secret."""
    key = base64.b32decode(re.sub(r"\s", "", secret).upper() + "=" * (-len(re.sub(r"\s", "", secret)) % 8))
    counter = int((time.time() if at is None else at) // step)
    mac = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = mac[-1] & 0x0F
    code = (struct.unpack(">I", mac[offset:offset + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits)


def _local_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))  # no packet is sent: this only picks the outgoing interface
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def _mac() -> str:
    return ":".join(re.findall("..", f"{uuid.getnode():012x}"))


def _public_ip() -> str:
    try:
        import httpx

        ip = httpx.get("https://api.ipify.org", timeout=4).text.strip()
        return ip if re.fullmatch(r"[0-9a-fA-F:.]{7,45}", ip) else FALLBACK_PUBLIC_IP
    except Exception:  # noqa: BLE001
        return FALLBACK_PUBLIC_IP


def _default_post(url: str, headers: dict[str, str], body: dict[str, Any] | None) -> dict[str, Any]:
    import httpx

    path = url.removeprefix(BASE)
    if path not in ALLOWED_PATHS:  # belt and braces: nothing but login and holdings can be called
        raise PermissionError(f"Angel One endpoint not allowed: {path}")
    r = httpx.request("POST" if path in POST_PATHS else "GET", url, headers=headers, json=body, timeout=30)
    try:
        out = r.json()
    except ValueError:  # e.g. a plain-text 403 "Access denied because of exceeding access rate"
        return {"status": False, "message": f"HTTP {r.status_code}: {r.text.strip()[:200]}", "http_status": r.status_code}
    if isinstance(out, dict):
        out.setdefault("http_status", r.status_code)
        if "errorCode" in out and "errorcode" not in out:  # some routes answer with this spelling
            out["errorcode"] = out["errorCode"]
        if "success" in out and "status" not in out:
            out["status"] = out["success"]
    return out if isinstance(out, dict) else {"status": False, "message": f"unexpected answer: {str(out)[:200]}"}


class AngelOneClient:
    def __init__(self, api_key: str, client_code: str, pin: str, db: Database, totp_secret: str = "",
                 public_ip: str = "", post: Poster = _default_post):
        if not (api_key and client_code and pin):
            raise ValueError("ANGEL_API_KEY, ANGEL_CLIENT_CODE and ANGEL_PIN must be set in .env")
        self.api_key = api_key
        self.client_code = client_code
        self.pin = pin
        self.totp_secret = totp_secret
        self.db = db
        self._post = post
        self._public_ip = public_ip
        self._ids: dict[str, str] | None = None

    @property
    def auto_login(self) -> bool:
        return bool(self.totp_secret)

    def _headers(self, jwt: str | None = None) -> dict[str, str]:
        if self._ids is None:
            self._ids = {"X-ClientLocalIP": _local_ip(), "X-ClientPublicIP": self._public_ip or _public_ip(),
                         "X-MACAddress": _mac()}
        h = {"Content-Type": "application/json", "Accept": "application/json", "X-UserType": "USER",
             "X-SourceID": "WEB", "X-PrivateKey": self.api_key, **self._ids}
        if jwt:
            h["Authorization"] = f"Bearer {jwt}"
        return h

    def login(self, code: str | None = None) -> str:
        """Log in with a TOTP code (typed, or made from ANGEL_TOTP_SECRET) and store today's session token."""
        code = (code or "").strip()
        if not code:
            if not self.totp_secret:
                raise PermissionError("Angel One login needed: enter today's TOTP code on the Settings tab")
            code = totp(self.totp_secret)
        if not re.fullmatch(r"\d{6}", code):
            raise ValueError("The TOTP code is 6 digits")
        res = self._post(BASE + LOGIN, self._headers(), {"clientcode": self.client_code, "password": self.pin, "totp": code})
        data = res.get("data") or {}
        jwt = str(data.get("jwtToken") or "").removeprefix("Bearer ").strip()
        if not res.get("status") or not jwt:
            msg = res.get("message") or "login refused"
            hint = {"AB1050": " (wrong TOTP: use the code under the QR code on the enable-TOTP page as ANGEL_TOTP_SECRET, "
                              "and check the PC clock)", "AB1007": " (wrong client code or PIN)"}.get(res.get("errorcode", ""), "")
            raise PermissionError(f"Angel One login failed: {msg}{hint}")
        self.db.save_token(PROVIDER, jwt, user_id=self.client_code)
        return jwt

    def is_connected(self) -> bool:
        return valid_token(self.db, PROVIDER) is not None

    def can_fetch(self) -> bool:
        """True if a call can be made now: logged in today, or able to log in by itself."""
        return self.auto_login or self.is_connected()

    def session(self) -> str:
        """Today's session token, logging in by itself when a TOTP secret is set (else PermissionError)."""
        return valid_token(self.db, PROVIDER) or self.login()

    def _call(self, path: str, body: dict[str, Any] | None) -> dict[str, Any]:
        """One authorised call; if the session ended elsewhere, log in again once (only with a TOTP secret)."""
        res = self._post(BASE + path, self._headers(self.session()), body)
        if not res.get("status") and str(res.get("errorcode", "")) in SESSION_ERRORS and self.totp_secret:
            self.db.delete_token(PROVIDER)
            res = self._post(BASE + path, self._headers(self.login()), body)
        return res

    def candles(self, symbol_token: str, start: str, end: str, exchange: str = "NSE") -> dict[str, Any]:
        """Daily candles between two 'YYYY-MM-DD HH:MM' times. Returns SmartAPI's answer as is."""
        return self._call(CANDLES, {"exchange": exchange, "symboltoken": str(symbol_token), "interval": "ONE_DAY",
                                    "fromdate": start, "todate": end})

    def fetch_holdings(self) -> list[Holding]:
        res = self._call(HOLDINGS, None)
        if not res.get("status"):
            old = self._call(HOLDINGS_OLD, None)
            if old.get("status"):
                res = old
            else:
                raise RuntimeError(f"Angel One holdings failed: {res.get('message') or res.get('errorcode') or 'no data'}")
        return parse_holdings(res.get("data"))


def parse_holdings(data: Any) -> list[Holding]:
    """Holdings from getAllHolding ({holdings: [...], totalholding: {...}}) or the older getHolding (a list)."""
    rows = data.get("holdings") if isinstance(data, dict) else data
    out = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        sym = str(r.get("tradingsymbol") or "").strip().upper().removesuffix("-EQ")  # keep -BE etc., like Zerodha
        qty = max(_num(r.get("quantity")) or 0, (_num(r.get("realisedquantity")) or 0) + (_num(r.get("t1quantity")) or 0))
        if not sym or qty <= 0:
            continue
        out.append(Holding(market="IN", symbol=sym, quantity=qty, avg_cost=_num(r.get("averageprice")) or None,
                           currency="INR", source=PROVIDER, exchange=str(r.get("exchange") or "NSE").upper(),
                           isin=r.get("isin") or None, last_price=_num(r.get("ltp"))))
    return out


def _num(v: Any) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None
