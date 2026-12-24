"""Fyers API v3 daily login (OAuth auth-code flow). Only market data is requested with the token."""

from __future__ import annotations

from typing import Any, Callable

from backend.storage.db import Database

PROVIDER = "fyers"


def _default_session_factory(**kwargs: Any) -> Any:
    from fyers_apiv3 import fyersModel

    return fyersModel.SessionModel(**kwargs)


class FyersAuth:
    def __init__(self, app_id: str, secret_key: str, redirect_url: str, db: Database,
                 session_factory: Callable[..., Any] = _default_session_factory):
        if not app_id or not secret_key:
            raise ValueError("FYERS_APP_ID and FYERS_SECRET_KEY must be set in .env")
        self.app_id = app_id
        self.secret_key = secret_key
        self.redirect_url = redirect_url
        self.db = db
        self._session_factory = session_factory

    def _session(self, state: str = "portfolio-bot") -> Any:
        return self._session_factory(
            client_id=self.app_id, secret_key=self.secret_key, redirect_uri=self.redirect_url,
            response_type="code", grant_type="authorization_code", state=state,
        )

    def login_url(self, state: str) -> str:
        return self._session(state).generate_authcode()

    def complete_login(self, auth_code: str) -> str:
        session = self._session()
        session.set_token(auth_code)
        resp = session.generate_token()
        token = resp.get("access_token") if isinstance(resp, dict) else None
        if not token:
            msg = resp.get("message") if isinstance(resp, dict) else resp
            raise PermissionError(f"Fyers login failed: {msg}")
        self.db.save_token(PROVIDER, token)
        return token
