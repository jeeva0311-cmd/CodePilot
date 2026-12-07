"""
CodePilot Agent — smart startup script.

Finds the first available, bindable port starting from 8000,
updates the .env PORT value, then starts Uvicorn.

Usage:
    python start.py           → uses port from .env (default 8000)
    python start.py --port 9000
"""
import sys
import os
import socket
import subprocess
from pathlib import Path

ROOT = Path(__file__).parent
BACKEND = ROOT / "backend"


def is_port_free(port: int, host: str = "127.0.0.1") -> bool:
    """Return True if the port is bindable right now."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def find_free_port(start: int = 8000, host: str = "127.0.0.1") -> int:
    """Find the first free port starting from `start`."""
    for port in range(start, start + 100):
        if is_port_free(port, host):
            return port
    raise RuntimeError(f"No free port found in range {start}–{start + 100}")


def read_env_port() -> int:
    env_file = ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("PORT=") and not line.startswith("#"):
                try:
                    return int(line.split("=", 1)[1].strip())
                except ValueError:
                    pass
    return 8000


def main():
    # Determine preferred port
    preferred = read_env_port()
    for arg in sys.argv[1:]:
        if arg.startswith("--port="):
            preferred = int(arg.split("=", 1)[1])
        elif arg == "--port" and sys.argv.index(arg) + 1 < len(sys.argv):
            preferred = int(sys.argv[sys.argv.index(arg) + 1])

    # Find an actually bindable port
    if is_port_free(preferred):
        port = preferred
    else:
        print(f"[WARN] Port {preferred} is not bindable. Scanning for free port...")
        port = find_free_port(preferred + 1 if preferred >= 8000 else 8000)
        print(f"[INFO] Using port {port}")

    print(f"\n  CodePilot Agent starting on http://127.0.0.1:{port}\n")

    env = os.environ.copy()
    env["PYTHONPATH"] = str(BACKEND)

    subprocess.run(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(BACKEND),
        env=env,
    )


if __name__ == "__main__":
    main()
