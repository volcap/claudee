"""Start the backend: python -m backend [--host 127.0.0.1] [--port 8000]"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

import uvicorn


def main() -> None:
    parser = argparse.ArgumentParser(description="Portfolio bot backend")
    parser.add_argument("--host", default="127.0.0.1", help="Default 127.0.0.1: the page opens on this computer only")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    _log_to_file()
    uvicorn.run("backend.api.app:create_app", factory=True, host=args.host, port=args.port, log_level="info")


def _log_to_file() -> None:
    """Also write the server log to data/logs/backend.log (rotated at 5 MB), so problems can be looked at later."""
    from logging.handlers import RotatingFileHandler

    from backend.config import Settings

    try:
        logs = Path(Settings().data_dir) / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        h = RotatingFileHandler(logs / "backend.log", maxBytes=5_000_000, backupCount=3, encoding="utf-8")
    except Exception:  # noqa: BLE001 - logging to a file is a convenience
        return
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    h.setLevel(logging.INFO)
    for name in ("", "uvicorn.error"):
        logging.getLogger(name).addHandler(h)


if __name__ == "__main__":
    main()
