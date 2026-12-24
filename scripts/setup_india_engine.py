"""Install the India engine (hopit-ai/india-trade-cli) at its pinned commit, in its own Python environment.

    python scripts/setup_india_engine.py

Works on Windows, macOS and Linux. Needs Python 3.11+ (3.12 on Windows). Uses git if installed, otherwise\ndownloads the pinned commit from GitHub as a zip. Safe to re-run: it updates to the pin.
The backend starts and stops the engine by itself; you never run it directly.
"""

from __future__ import annotations

import io
import os
import shutil
import stat
import subprocess
import sys
import urllib.request
import venv
import zipfile
from pathlib import Path

REPO = "https://github.com/hopit-ai/india-trade-cli.git"
COMMIT = "fd03578ae0cb10ef2cc7fc1f1f9a5992a028a230"

ROOT = Path(__file__).resolve().parent.parent
ENGINE_DIR = ROOT / "vendor" / "india-trade-cli"
VENV_DIR = ROOT / "vendor" / ".venv-india"


def pinned_already() -> bool:
    """The engine folder already holds the pinned commit (a zip unpack, or a git checkout)."""
    marker = ENGINE_DIR / "PINNED_COMMIT"
    if marker.exists() and marker.read_text(encoding="utf-8").strip() == COMMIT:
        return True
    head = ENGINE_DIR / ".git" / "HEAD"
    return (head.exists() and head.read_text(encoding="utf-8").strip() == COMMIT
            and (ENGINE_DIR / "agent" / "multi_agent.py").exists())


def force_rmtree(path: Path) -> None:
    """shutil.rmtree that also removes read-only files (Windows marks git's object files read-only)."""
    def clear_and_retry(func, target, _exc):
        os.chmod(target, stat.S_IWRITE)
        func(target)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=clear_and_retry)
    else:
        shutil.rmtree(path, onerror=clear_and_retry)


def download_archive() -> None:
    """No git on this computer: download the pinned commit as a zip from GitHub instead."""
    url = f"https://codeload.github.com/hopit-ai/india-trade-cli/zip/{COMMIT}"
    marker = ENGINE_DIR / "PINNED_COMMIT"
    if marker.exists() and marker.read_text(encoding="utf-8").strip() == COMMIT:
        print("India engine already at the pinned commit")
        return
    print(f"git not found; downloading {url}")
    with urllib.request.urlopen(url, timeout=120) as resp:
        extract_zip(resp.read())


def extract_zip(data: bytes) -> None:
    print(f"unpacking the India engine into {ENGINE_DIR}")
    if ENGINE_DIR.exists():
        force_rmtree(ENGINE_DIR)
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        top = zf.namelist()[0].split("/")[0]
        tmp = ENGINE_DIR.parent / "_india_download"
        if tmp.exists():
            force_rmtree(tmp)
        zf.extractall(tmp)
    (tmp / top).rename(ENGINE_DIR)
    force_rmtree(tmp)


def run(*cmd: str, cwd: Path | None = None) -> None:
    print("$", " ".join(cmd))
    subprocess.run(cmd, cwd=cwd, check=True)


def main() -> None:
    if sys.version_info < (3, 11):
        raise SystemExit("Python 3.11 or newer is needed")
    ENGINE_DIR.parent.mkdir(parents=True, exist_ok=True)
    local_zip = ENGINE_DIR.parent / f"india-trade-cli-{COMMIT[:7]}.zip"
    if pinned_already():
        print("India engine source already at the pinned commit")
    elif local_zip.exists():
        extract_zip(local_zip.read_bytes())
    elif shutil.which("git"):
        if not (ENGINE_DIR / ".git").exists():
            if ENGINE_DIR.exists():
                force_rmtree(ENGINE_DIR)  # an earlier download without git: replace it with a clone
            run("git", "clone", "--filter=blob:none", REPO, str(ENGINE_DIR))
        try:
            run("git", "-C", str(ENGINE_DIR), "fetch", "--quiet", "origin", COMMIT)
        except subprocess.CalledProcessError:
            run("git", "-C", str(ENGINE_DIR), "fetch", "--quiet", "origin")
        run("git", "-C", str(ENGINE_DIR), "checkout", "--quiet", COMMIT)
    else:
        download_archive()
    (ENGINE_DIR / "PINNED_COMMIT").write_text(COMMIT + "\n", encoding="utf-8")

    if not VENV_DIR.exists():
        print(f"creating {VENV_DIR}")
        venv.create(VENV_DIR, with_pip=True)
    py = VENV_DIR / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    run(str(py), "-m", "pip", "install", "--upgrade", "pip")
    run(str(py), "-m", "pip", "install", "-e", str(ENGINE_DIR), "pytest", "httpx")

    print("\nChecking the engine (no network needed)...")
    run(str(py), "-c",
        "import sys; sys.path.insert(0, r'%s'); "
        "from engines.india_vibe import service; print('lock-down:', service.lock_down()); "
        "print(service.registry_report(service.build_equity_registry([]))['options_tools'] == [] and 'no options tools' )"
        % ROOT, cwd=ENGINE_DIR)
    print(f"\nIndia engine ready: {ENGINE_DIR.name} @ {COMMIT[:7]}. Restart the backend to use it.")


if __name__ == "__main__":
    main()
