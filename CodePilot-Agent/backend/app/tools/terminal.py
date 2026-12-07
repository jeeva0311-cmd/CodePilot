"""
run_command tool — controlled subprocess execution inside the workspace.
"""
import subprocess
import time
import sys
from pathlib import Path
from app.security.sandbox import validate_command, validate_path
from app.config import settings


def _kill_process_tree(pid: int):
    """Kill a process AND its children on Windows (taskkill) or POSIX (killpg)."""
    import sys
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True, timeout=10,
            )
        else:
            import os
            import signal
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except Exception:
                os.kill(pid, signal.SIGKILL)
    except Exception:
        pass


def run_command(
    workspace: str,
    command: str,
    working_directory: str = "",
    timeout: int = None,
) -> dict:
    """Execute a development command. Returns stdout, stderr, exit_code, duration.

    Uses Popen + tree-kill so that on Windows a shell=True timeout kills the
    whole process tree (cmd.exe + any children), preventing pipe deadlocks.
    """
    if timeout is None:
        timeout = settings.COMMAND_TIMEOUT

    # Validate command against allowlist / blocklist
    safe, reason = validate_command(command)
    if not safe:
        return {
            "success": False,
            "error": reason,
            "stdout": "",
            "stderr": reason,
            "exit_code": -1,
            "command": command,
            "duration_seconds": 0,
        }

    # Resolve working directory
    cwd = Path(workspace)
    if working_directory:
        try:
            cwd = validate_path(working_directory, workspace)
        except ValueError as exc:
            return {"success": False, "error": str(exc), "stdout": "", "stderr": str(exc), "exit_code": -1, "command": command, "duration_seconds": 0}

    if not cwd.exists():
        return {"success": False, "error": f"Working directory not found: {cwd}", "stdout": "", "stderr": "", "exit_code": -1, "command": command, "duration_seconds": 0}

    start = time.time()
    timed_out = False
    proc = None
    stdout = stderr = ""
    exit_code = -1

    try:
        proc = subprocess.Popen(
            command,
            shell=True,
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
            exit_code = proc.returncode
        except subprocess.TimeoutExpired:
            timed_out = True
            # Kill the whole tree — children keep pipes open otherwise (Windows)
            _kill_process_tree(proc.pid)
            try:
                stdout, stderr = proc.communicate(timeout=5)
            except Exception:
                pass
            stderr = (stderr or "") + f"\nCommand timed out after {timeout} seconds and was terminated."
            exit_code = proc.returncode if proc.returncode is not None else -1
    except Exception as exc:
        stdout, stderr = "", str(exc)
        exit_code = -1
        if proc is not None:
            try:
                _kill_process_tree(proc.pid)
            except Exception:
                pass

    duration = round(time.time() - start, 3)

    # Truncate very long outputs
    max_out = 8000
    if len(stdout or "") > max_out:
        stdout = stdout[:max_out] + "\n… [output truncated] …"
    if len(stderr or "") > max_out:
        stderr = stderr[:max_out] + "\n… [output truncated] …"

    return {
        "success": (exit_code == 0) and not timed_out,
        "command": command,
        "working_directory": str(cwd),
        "stdout": stdout or "",
        "stderr": stderr or "",
        "exit_code": exit_code,
        "duration_seconds": duration,
        "timed_out": timed_out,
    }
