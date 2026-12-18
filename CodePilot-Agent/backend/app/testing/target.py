"""
Live target URL resolution, ephemeral Uvicorn fallback, and test artifact storage.
"""
from __future__ import annotations

import contextlib
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Iterator

import httpx

from app.config import settings


def artifacts_root(run_id: str) -> Path:
    base = Path(settings.DATABASE_PATH).resolve().parent / "testing_artifacts" / run_id
    base.mkdir(parents=True, exist_ok=True)
    return base


def _is_alive(url: str, timeout: float = 2.0) -> bool:
    try:
        r = httpx.get(f"{url.rstrip('/')}/api/health", timeout=timeout)
        return r.status_code == 200
    except Exception:
        return False


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextlib.contextmanager
def ensure_live_target(preferred_url: str = "http://127.0.0.1:8000", temp_workspace: str = "") -> Iterator[str]:
    """
    Yield a reachable base URL for the live FastAPI application.
    Reuses *preferred_url* if already responding; otherwise boots an ephemeral
    Uvicorn process on 127.0.0.1:<free_port> and shuts it down cleanly on exit.
    """
    url = (preferred_url or "http://127.0.0.1:8000").rstrip("/")
    if _is_alive(url):
        yield url
        return

    port = _free_port()
    ephemeral_url = f"http://127.0.0.1:{port}"
    backend_dir = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(backend_dir)
    if temp_workspace:
        env["DEFAULT_WORKSPACE"] = temp_workspace

    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(backend_dir),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.time() + 30.0
        while time.time() < deadline:
            if _is_alive(ephemeral_url, timeout=1.5):
                break
            if proc.poll() is not None:
                raise RuntimeError(f"Ephemeral server exited early with code {proc.returncode}")
            time.sleep(0.5)
        else:
            raise TimeoutError(f"Ephemeral target server failed to respond on {ephemeral_url}")
        yield ephemeral_url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
