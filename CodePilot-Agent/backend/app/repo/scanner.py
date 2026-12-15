"""
Repository scanner — builds a lightweight graph of:
  • Files and their sizes / languages
  • Classes and top-level functions defined per file
  • Import relationships (which file imports which module)
  • Dependency edges between project-local modules

The graph is intentionally simple (plain dicts + lists) so it can be
serialised to JSON and injected into LLM context without extra dependencies.

Usage::

    scanner = RepoScanner(root="/path/to/project")
    graph   = scanner.build()           # RepoGraph
    summary = graph.summary_text()      # concise text for LLM context
    impact  = graph.impact_of("foo.py") # files that import foo.py
"""
from __future__ import annotations

import ast
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

# File extensions we can partially parse (non-Python shows imports via regex)
_PY = {".py"}
_JS = {".js", ".ts", ".jsx", ".tsx", ".mjs"}
_ALL = _PY | _JS | {".java", ".go", ".rb", ".rs", ".cpp", ".c", ".cs", ".php"}

# Directories to always skip
_SKIP_DIRS = {
    "__pycache__", ".git", "node_modules", ".venv", "venv", "env",
    ".pytest_cache", "dist", "build", ".mypy_cache", "generated",
    "chroma", ".kiro",
}

MAX_FILE_BYTES = 256 * 1024  # skip files > 256 KB


# ── Data classes ─────────────────────────────────────────────────────────────

@dataclass
class FileNode:
    path: str               # relative to repo root
    language: str
    size_bytes: int
    classes: list[str] = field(default_factory=list)
    functions: list[str] = field(default_factory=list)
    imports: list[str] = field(default_factory=list)   # raw module names
    local_deps: list[str] = field(default_factory=list) # relative paths of local imports

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "language": self.language,
            "size_bytes": self.size_bytes,
            "classes": self.classes,
            "functions": self.functions,
            "imports": self.imports,
            "local_deps": self.local_deps,
        }


@dataclass
class RepoGraph:
    root: str
    files: dict[str, FileNode] = field(default_factory=dict)  # rel_path → FileNode

    # ── Queries ──────────────────────────────────────────────────────────────

    def impact_of(self, rel_path: str) -> list[str]:
        """Return all files that (directly) import rel_path."""
        norm = rel_path.replace("\\", "/")
        return [
            f.path for f in self.files.values()
            if norm in [d.replace("\\", "/") for d in f.local_deps]
        ]

    def neighbours(self, rel_path: str) -> dict[str, list[str]]:
        """Files this file imports and files that import this file."""
        node = self.files.get(rel_path)
        return {
            "imports": node.local_deps if node else [],
            "imported_by": self.impact_of(rel_path),
        }

    def find_symbol(self, name: str) -> list[str]:
        """Return file paths that define a class or function called name."""
        return [
            f.path for f in self.files.values()
            if name in f.classes or name in f.functions
        ]

    def summary_text(self, max_files: int = 80) -> str:
        """Compact multi-line string suitable for LLM context injection."""
        lines = [f"Repository: {self.root}  ({len(self.files)} files indexed)\n"]
        # Sort by number of dependents (most-imported first) for relevance
        ranked = sorted(
            self.files.values(),
            key=lambda f: len(self.impact_of(f.path)),
            reverse=True,
        )
        for node in ranked[:max_files]:
            symbols = ", ".join(node.classes + node.functions)[:80]
            deps = ", ".join(node.local_deps[:5])
            line = f"  {node.path} [{node.language}]"
            if symbols:
                line += f"  defines: {symbols}"
            if deps:
                line += f"  imports: {deps}"
            lines.append(line)
        if len(self.files) > max_files:
            lines.append(f"  ... and {len(self.files) - max_files} more files")
        return "\n".join(lines)

    def to_dict(self) -> dict:
        return {
            "root": self.root,
            "file_count": len(self.files),
            "files": {k: v.to_dict() for k, v in self.files.items()},
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)


# ── Scanner ──────────────────────────────────────────────────────────────────

class RepoScanner:
    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()

    def build(self) -> RepoGraph:
        graph = RepoGraph(root=str(self.root))
        for abs_path in self._walk():
            rel = str(abs_path.relative_to(self.root)).replace("\\", "/")
            lang = _lang(abs_path)
            size = abs_path.stat().st_size
            if size > MAX_FILE_BYTES:
                graph.files[rel] = FileNode(rel, lang, size)
                continue
            try:
                src = abs_path.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
            classes, funcs, imports = _parse(abs_path, src, lang)
            local_deps = _resolve_local(imports, abs_path, self.root, lang)
            graph.files[rel] = FileNode(
                path=rel, language=lang, size_bytes=size,
                classes=classes, functions=funcs,
                imports=imports, local_deps=local_deps,
            )
        return graph

    def _walk(self):
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [
                d for d in dirnames
                if d not in _SKIP_DIRS and not d.startswith(".")
            ]
            for fn in filenames:
                p = Path(dirpath) / fn
                if p.suffix in _ALL:
                    yield p


# ── Language detection ────────────────────────────────────────────────────────

def _lang(path: Path) -> str:
    s = path.suffix.lower()
    if s == ".py": return "python"
    if s in (".js", ".mjs"): return "javascript"
    if s in (".ts",): return "typescript"
    if s in (".jsx",): return "jsx"
    if s in (".tsx",): return "tsx"
    if s == ".java": return "java"
    if s == ".go": return "go"
    if s == ".rb": return "ruby"
    if s == ".rs": return "rust"
    if s in (".cpp", ".cc"): return "cpp"
    if s == ".c": return "c"
    if s == ".cs": return "csharp"
    if s == ".php": return "php"
    return s.lstrip(".")


# ── Python AST parser ─────────────────────────────────────────────────────────

def _parse_python(src: str) -> tuple[list, list, list]:
    classes, funcs, imports = [], [], []
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return classes, funcs, imports
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            classes.append(node.name)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            # Only top-level functions (parent is Module)
            funcs.append(node.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                imports.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imports.append(node.module)
    # Keep only top-level function names (not nested)
    top_funcs = []
    for node in ast.iter_child_nodes(ast.parse(src)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            top_funcs.append(node.name)
    return classes, top_funcs, list(dict.fromkeys(imports))


# ── Generic regex parser for JS/TS/other ─────────────────────────────────────

import re as _re

_IMPORT_RE = _re.compile(
    r"""(?:import\s+.*?\s+from\s+['"]([^'"]+)['"]"""
    r"""|require\s*\(\s*['"]([^'"]+)['"]\s*\))""",
    _re.MULTILINE,
)
_CLASS_RE  = _re.compile(r"(?:^|\s)class\s+(\w+)", _re.MULTILINE)
_FUNC_RE   = _re.compile(
    r"(?:^|\s)(?:function\s+(\w+)|const\s+(\w+)\s*=\s*(?:async\s*)?\()",
    _re.MULTILINE,
)


def _parse_generic(src: str) -> tuple[list, list, list]:
    imports = [m.group(1) or m.group(2) for m in _IMPORT_RE.finditer(src) if m.group(1) or m.group(2)]
    classes = [m.group(1) for m in _CLASS_RE.finditer(src)]
    funcs   = [m.group(1) or m.group(2) for m in _FUNC_RE.finditer(src) if m.group(1) or m.group(2)]
    return classes, funcs, list(dict.fromkeys(imports))


def _parse(path: Path, src: str, lang: str) -> tuple[list, list, list]:
    if lang == "python":
        return _parse_python(src)
    return _parse_generic(src)


# ── Resolve local imports to relative file paths ──────────────────────────────

def _resolve_local(imports: list[str], file: Path, root: Path, lang: str) -> list[str]:
    local = []
    for mod in imports:
        # Python dotted module → try to find relative path
        if lang == "python":
            # e.g. "app.api.auth" in repo → "app/api/auth.py"
            parts = mod.replace(".", "/")
            candidates = [
                root / (parts + ".py"),
                root / parts / "__init__.py",
            ]
            for c in candidates:
                if c.exists():
                    rel = str(c.relative_to(root)).replace("\\", "/")
                    local.append(rel)
                    break
        else:
            # JS/TS relative imports like "./utils" or "../lib/helper"
            if mod.startswith("."):
                for ext in ("", ".js", ".ts", ".jsx", ".tsx", "/index.js", "/index.ts"):
                    candidate = (file.parent / (mod + ext)).resolve()
                    if candidate.exists():
                        try:
                            rel = str(candidate.relative_to(root)).replace("\\", "/")
                            local.append(rel)
                        except ValueError:
                            pass
                        break
    return list(dict.fromkeys(local))
