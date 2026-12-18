"""
Security sandbox — path validation, command policy, execution isolation.
Generated projects live in isolated per-project folders under GENERATED_ROOT.
"""
import re
from pathlib import Path

from app.factory.config import settings

# ── Path validation ──────────────────────────────────────────────────────────
def validate_path(path: str, root: str) -> Path:
    """Resolve *path* against *root*; raise ValueError if it escapes."""
    base = Path(root).resolve()
    target = (base / path).resolve() if not Path(path).is_absolute() else Path(path).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        raise ValueError(f"Path escapes the project workspace: {path}")
    return target


# ── Command policy ───────────────────────────────────────────────────────────
_ALLOWED_PREFIXES = [
    "python", "py ", "pytest", "pip",
    "node", "npm", "npx",
    "git status", "git log", "git diff",
    "echo", "dir", "ls", "type",
]

_BLOCKED_RE = [re.compile(p, re.IGNORECASE) for p in [
    r"rm\s+-rf", r"rmdir\s+/s", r"del\s+/[fqs]", r"format\s+[a-z]:",
    r"shutdown", r"reboot", r"reg\s+(add|delete)", r"net\s+(user|localgroup)",
    r"curl\s+.*\|\s*sh", r"wget\s+.*\|\s*sh", r"powershell.*-enc",
    r"Remove-Item.*-Recurse", r"mklink\s+/[dj]", r"icacls", r"cacls",
]]


def validate_command(command: str) -> tuple[bool, str]:
    for pattern in _BLOCKED_RE:
        if pattern.search(command):
            return False, f"Command blocked by security policy: {pattern.pattern}"
    lowered = command.strip().lower()
    for prefix in _ALLOWED_PREFIXES:
        if lowered.startswith(prefix.lower()):
            return True, "allowed"
    return False, (
        f"Command '{command[:60]}' is not in the allowed list. "
        "Only development commands (python, pytest, npm, node, pip, git status) are permitted."
    )


# ── Secret detection ────────────────────────────────────────────────────────
_SECRET_RE = [
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"gsk_[A-Za-z0-9]{20,}"),
    re.compile(r"ghp_[A-Za-z0-9]{36}"),
    re.compile(r"(?:password|secret|api[_-]?key)\s*=\s*['\"]?[^\s'\"]{8,}", re.IGNORECASE),
    re.compile(r"Bearer\s+[A-Za-z0-9\-._~+/]{20,}"),
]


def scan_for_secrets(text: str) -> list[dict]:
    """Return list of secret findings (type, sample-removed, line)."""
    findings = []
    for i, line in enumerate(text.splitlines(), 1):
        for pattern in _SECRET_RE:
            m = pattern.search(line)
            if m:
                findings.append({
                    "line": i,
                    "match_type": "secret",
                    "excerpt": m.group(0)[:8] + "…[REDACTED]",
                })
    return findings


# ── Insecure code pattern detection (Security Review Agent heuristics) ──────
_INSECURE_PATTERNS = [
    (re.compile(r"eval\s*\(", re.IGNORECASE), "Use of eval() — arbitrary code execution risk"),
    (re.compile(r"exec\s*\(", re.IGNORECASE), "Use of exec() — arbitrary code execution risk"),
    (re.compile(r"pickle\.loads", re.IGNORECASE), "pickle.loads — unsafe deserialization"),
    (re.compile(r"subprocess\.(call|run)\(.*shell\s*=\s*True", re.IGNORECASE), "subprocess with shell=True — command injection risk"),
    (re.compile(r"os\.system\s*\(", re.IGNORECASE), "os.system — command injection risk"),
    (re.compile(r"password\s*=\s*['\"][^'\"]+['\"]", re.IGNORECASE), "Hardcoded password/credential"),
    (re.compile(r"verify\s*=\s*False", re.IGNORECASE), "SSL verification disabled (verify=False)"),
    (re.compile(r"\bmd5\b", re.IGNORECASE), "MD5 hash usage — cryptographically weak"),
    (re.compile(r"debug\s*=\s*True", re.IGNORECASE), "Debug mode enabled in code"),
]


def scan_insecure_patterns(code: str) -> list[dict]:
    findings = []
    for i, line in enumerate(code.splitlines(), 1):
        for pattern, description in _INSECURE_PATTERNS:
            if pattern.search(line):
                findings.append({"line": i, "issue": description, "excerpt": line.strip()[:100]})
    return findings


def project_root(project_id: str) -> Path:
    """Isolated workspace folder for a generated project."""
    root = Path(settings.GENERATED_ROOT) / project_id
    root.mkdir(parents=True, exist_ok=True)
    return root


_IGNORED_IMPORT_DIRS = {
    ".git", ".hg", ".svn", "__pycache__", "node_modules", ".venv", "venv",
    "env", ".pytest_cache", ".mypy_cache", ".tox", "dist", "build", "chroma",
    ".idea", ".vscode", ".next", "coverage", "htmlcov", "generated",
}

_PROTECTED_IMPORT_NAMES = {
    ".env", ".env.local", ".env.production", ".env.development",
    "id_rsa", "id_ed25519", ".npmrc", ".pypirc",
}


def is_safe_import_relpath(rel_path: str) -> bool:
    """Return True if *rel_path* is safe to import/sync (excludes VCS, venvs, secrets, DBs, traversal)."""
    norm = rel_path.replace("\\", "/").strip("/")
    if not norm or norm.startswith("..") or "/../" in norm:
        return False
    parts = [p for p in norm.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        return False
    if any(p.lower() in _IGNORED_IMPORT_DIRS for p in parts[:-1]):
        return False
    leaf = parts[-1].lower()
    if leaf in _IGNORED_IMPORT_DIRS or leaf in _PROTECTED_IMPORT_NAMES:
        return False
    if leaf.startswith(".env.") or leaf.endswith((".db", ".db-wal", ".db-shm", ".sqlite", ".sqlite3", ".pem", ".key")):
        return False
    return True


def validate_import_folder(folder_path: str) -> Path:
    """Validate a user-supplied local folder path for safe repository import."""
    raw = (folder_path or "").strip()
    if not raw:
        raise ValueError("Folder path is required")
    p = Path(raw).expanduser().resolve()
    if not p.exists() or not p.is_dir():
        raise ValueError(f"Directory does not exist: {folder_path}")
    # Never allow importing an entire drive / filesystem root
    if p == p.parent:
        raise ValueError("Cannot import a filesystem root directory")
    return p
