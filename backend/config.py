"""Settings: secrets from .env / environment, everything else from config/*.yaml."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = PROJECT_ROOT / "config"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=PROJECT_ROOT / ".env", extra="ignore")

    app_username: str = "me"
    app_password: str = ""

    data_dir: Path = PROJECT_ROOT / "data"

    kite_api_key: str = ""
    kite_api_secret: str = ""

    # Angel One SmartAPI (holdings only)
    angel_api_key: str = ""
    angel_client_code: str = ""
    angel_pin: str = ""
    angel_totp_secret: str = ""

    fyers_app_id: str = ""
    fyers_secret_key: str = ""
    fyers_redirect_url: str = "http://127.0.0.1:8000/fyers/callback"

    history_years: int = 2
    scheduler_enabled: bool = True

    # AI model for the engines' debate and synthesis (free: Gemini API key, or a local Ollama model)
    ai_provider: str = "gemini"
    ai_model: str = "gemini-3.5-flash-lite"  # free tier: ~10 calls/min, 500/day
    gemini_api_key: str = ""
    ollama_base_url: str = "http://localhost:11434/v1"
    ollama_model: str = ""

    india_engine_port: int = 8765

    config_dir: Path = CONFIG_DIR

    @property
    def db_path(self) -> Path:
        return Path(self.data_dir) / "portfolio.duckdb"

    @property
    def zerodha_configured(self) -> bool:
        return bool(self.kite_api_key and self.kite_api_secret)

    @property
    def angel_configured(self) -> bool:
        return bool(self.angel_api_key and self.angel_client_code and self.angel_pin)

    @property
    def fyers_configured(self) -> bool:
        return bool(self.fyers_app_id and self.fyers_secret_key)

    @property
    def ai_configured(self) -> bool:
        if self.ai_provider == "ollama":
            return bool(self.ollama_model)
        return bool(self.gemini_api_key)

    def ai_env(self) -> dict[str, str]:
        """AI settings handed to the engine processes (and nothing else)."""
        env = {"AI_PROVIDER": self.ai_provider, "AI_MODEL": self.ai_model}
        if self.ai_provider == "ollama":
            env.update({"OLLAMA_BASE_URL": self.ollama_base_url, "OLLAMA_MODEL": self.ollama_model,
                        "AI_MODEL": self.ollama_model})
        elif self.gemini_api_key:
            env["GEMINI_API_KEY"] = self.gemini_api_key
        return env

    def yaml_config(self) -> dict[str, Any]:
        return load_yaml(Path(self.config_dir) / "settings.yaml")

    def watchlist(self) -> list[dict[str, str]]:
        data = load_yaml(Path(self.config_dir) / "watchlist.yaml")
        return [s for s in (data.get("stocks") or []) if s]


def load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


@lru_cache
def get_settings() -> Settings:
    return Settings()
