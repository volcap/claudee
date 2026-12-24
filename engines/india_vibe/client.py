"""Backend side of the India engine: start the service process, check it, and call it."""

from __future__ import annotations

import json
import logging
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import json

import httpx

log = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ENGINE_DIR = PROJECT_ROOT / "vendor" / "india-trade-cli"
VENV_DIR = PROJECT_ROOT / "vendor" / ".venv-india"

# Environment passed through to the engine (AI model settings); nothing else from our .env leaks into it
PASS_THROUGH = ("AI_PROVIDER", "AI_MODEL", "AI_FAST_PROVIDER", "AI_FAST_MODEL", "AI_DEEP_PROVIDER", "AI_DEEP_MODEL",
                "GEMINI_API_KEY", "GOOGLE_API_KEY", "OLLAMA_BASE_URL", "OLLAMA_MODEL")


class EngineUnavailable(RuntimeError):
    pass


def venv_python() -> Path:
    return VENV_DIR / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")


def installed() -> bool:
    return venv_python().exists() and (ENGINE_DIR / "agent" / "multi_agent.py").exists()


def _free_port(preferred: int) -> int:
    for port in (preferred, 0):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
                return s.getsockname()[1]
            except OSError:
                continue
    raise EngineUnavailable("no free local port for the India engine")


class IndiaEngine:
    """Owns the engine process. `client()` waits for it to be ready."""

    def __init__(self, data_dir: Path, port: int = 8765, timeout: float = 300.0, ai_env: dict[str, str] | None = None):
        self.data_dir = Path(data_dir)
        self.preferred_port = port
        self.timeout = timeout
        self.ai_env = ai_env or {}
        self.proc: subprocess.Popen | None = None
        self.port: int | None = None
        self.token = secrets.token_urlsafe(24)
        self._ready = threading.Event()
        self._error: str | None = None
        self._lock = threading.Lock()
        self.health: dict[str, Any] | None = None

    # ── lifecycle ────────────────────────────────────────────
    def start(self) -> None:
        """Start the process and wait for health in a background thread (never blocks the web server)."""
        with self._lock:
            if self.proc and self.proc.poll() is None:
                return
            if not installed():
                self._error = "India engine not installed: run: python scripts/setup_india_engine.py"
                self._ready.set()
                return
            self.port = _free_port(self.preferred_port)
            # Our broker and app secrets never reach the engine process
            env = {k: v for k, v in os.environ.items()
                   if not k.upper().startswith(("KITE_", "FYERS_", "APP_", "ZERODHA", "ANGEL"))}
            env.update({k: v for k, v in self.ai_env.items() if v})
            env.update({
                "INDIA_ENGINE_TOKEN": self.token, "INDIA_ENGINE_PORT": str(self.port),
                "INDIA_ENGINE_DIR": str(ENGINE_DIR), "PYTHONPATH": str(PROJECT_ROOT),
                "TRADING_PLATFORM_HOME": str(self.data_dir / "india-engine"),
                "TRADING_PLATFORM_PDF_DIR": str(self.data_dir / "india-engine" / "pdf"),
                "PYTHONUNBUFFERED": "1",
                # Windows writes a redirected stdout in the ANSI code page (cp1252); india-trade-cli prints
                # symbols such as the gear before each tool call, which crashed the AI debate there
                "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1",
            })
            logs = self.data_dir / "logs"
            logs.mkdir(parents=True, exist_ok=True)
            self._log = open(logs / "india-engine.log", "ab")
            self.proc = subprocess.Popen([str(venv_python()), "-m", "engines.india_vibe.service"], cwd=str(ENGINE_DIR),
                                         env=env, stdout=self._log, stderr=subprocess.STDOUT)
            self._ready.clear()
            self._error = None
        threading.Thread(target=self._wait_healthy, daemon=True).start()

    def _wait_healthy(self, limit: float = 90.0) -> None:
        deadline = time.time() + limit
        while time.time() < deadline:
            if self.proc is None or self.proc.poll() is not None:
                self._error = "India engine exited on start; see data/logs/india-engine.log"
                break
            try:
                self.health = self._get("/health", timeout=5)
                self._error = None
                log.info("India engine ready on port %s (commit %s)", self.port, self.health.get("engine_commit"))
                break
            except Exception:  # noqa: BLE001 - not up yet
                time.sleep(1)
        else:
            self._error = "India engine did not become ready within 90 s; see data/logs/india-engine.log"
        self._ready.set()

    def stop(self) -> None:
        with self._lock:
            if self.proc and self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
            self.proc = None

    # ── calls ────────────────────────────────────────────────
    def _get(self, path: str, timeout: float) -> dict[str, Any]:
        r = httpx.get(f"http://127.0.0.1:{self.port}{path}", headers={"X-Engine-Token": self.token}, timeout=timeout)
        r.raise_for_status()
        return r.json()

    def _start_if_installed_since(self) -> None:
        """The engine was installed after the server started: start it now instead of waiting for a restart."""
        if self.proc is None and installed() and self._error and "not installed" in self._error:
            self.start()

    def status(self) -> dict[str, Any]:
        if not installed():
            return {"installed": False, "ready": False, "error": "not installed: run: python scripts/setup_india_engine.py"}
        self._start_if_installed_since()
        running = self.proc is not None and self.proc.poll() is None
        return {"installed": True, "running": running, "ready": bool(self.health) and running and not self._error,
                "error": self._error, "health": self.health}

    def analyze(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._call("/analyze", payload, self.timeout)

    def ipo_analyze(self, payload: dict[str, Any]) -> dict[str, Any]:
        """AI analysis of an IPO offer document (four paced AI calls: a few minutes)."""
        return self._call("/ipo/analyze", payload, max(self.timeout, 900.0))

    def _call(self, path: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        self._start_if_installed_since()
        if not self._ready.wait(timeout=100):
            raise EngineUnavailable("India engine is still starting")
        if self._error:
            raise EngineUnavailable(self._error)
        if self.proc is None or self.proc.poll() is not None:
            self.start()  # crashed: restart once
            self._ready.wait(timeout=100)
            if self._error:
                raise EngineUnavailable(self._error)
        try:
            # dates and other non-JSON values become strings (httpx's own encoder raised TypeError on a date,
            # which stopped every IPO analysis before it reached the engine)
            body = json.dumps(payload, default=str)
            r = httpx.post(f"http://127.0.0.1:{self.port}{path}", content=body,
                           headers={"X-Engine-Token": self.token, "Content-Type": "application/json"}, timeout=timeout)
        except httpx.HTTPError as e:
            raise EngineUnavailable(f"India engine call failed: {e}") from e
        if r.status_code != 200:
            raise EngineUnavailable(f"India engine error {r.status_code}: {r.text[:300]}")
        return r.json()
