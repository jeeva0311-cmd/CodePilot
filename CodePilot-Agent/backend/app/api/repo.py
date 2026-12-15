"""
Repository understanding endpoints.

GET  /api/repo/scan        — scan workspace and return the full repo graph
GET  /api/repo/file        — AST details for a single file
GET  /api/repo/symbol      — find files defining a symbol (class / function)
GET  /api/repo/impact      — files that import a given file
GET  /api/repo/neighbours  — a file's direct import edges (both directions)
POST /api/repo/context     — compact repo-context snippet for LLM injection
"""
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from app.workspace import workspace_manager
from app.repo.scanner import RepoScanner

router = APIRouter()

# Simple in-process cache: re-scan if workspace changes
_CACHE: dict = {"root": None, "graph": None}


def _get_graph(root: str = None):
    r = root or workspace_manager.path
    if _CACHE["root"] != r or _CACHE["graph"] is None:
        _CACHE["root"] = r
        _CACHE["graph"] = RepoScanner(r).build()
    return _CACHE["graph"]


def _invalidate():
    _CACHE["root"] = None
    _CACHE["graph"] = None


@router.get("/repo/scan")
def scan_repo(root: str = Query(None, description="Workspace path; defaults to current workspace")):
    """Return the full repository graph (files, classes, functions, imports)."""
    _invalidate()  # always fresh on explicit scan
    try:
        graph = _get_graph(root)
    except Exception as exc:
        raise HTTPException(400, f"Scan failed: {exc}")
    return graph.to_dict()


@router.get("/repo/summary")
def repo_summary(root: str = Query(None)):
    """Return a compact text summary suitable for injecting into LLM context."""
    try:
        graph = _get_graph(root)
    except Exception as exc:
        raise HTTPException(400, str(exc))
    return {"summary": graph.summary_text(), "file_count": len(graph.files)}


@router.get("/repo/file")
def file_details(
    path: str = Query(..., description="Relative path from workspace root"),
    root: str = Query(None),
):
    """Return AST details (classes, functions, imports, local deps) for one file."""
    graph = _get_graph(root)
    node = graph.files.get(path) or graph.files.get(path.replace("\\", "/"))
    if not node:
        # Try a prefix-match for convenience
        matches = [v for k, v in graph.files.items() if k.endswith(path.replace("\\", "/"))]
        if not matches:
            raise HTTPException(404, f"File not in graph: {path}")
        node = matches[0]
    return node.to_dict()


@router.get("/repo/symbol")
def find_symbol(name: str = Query(..., description="Class or function name to search for")):
    """Return all files that define the given symbol."""
    graph = _get_graph()
    files = graph.find_symbol(name)
    return {"symbol": name, "defined_in": files}


@router.get("/repo/impact")
def impact_analysis(
    path: str = Query(..., description="Relative file path"),
    root: str = Query(None),
):
    """Return all files that (directly) depend on / import the given file."""
    graph = _get_graph(root)
    return {"path": path, "imported_by": graph.impact_of(path)}


@router.get("/repo/neighbours")
def neighbours(
    path: str = Query(..., description="Relative file path"),
    root: str = Query(None),
):
    """Return a file's import-edges in both directions."""
    graph = _get_graph(root)
    return {"path": path, **graph.neighbours(path)}


class ContextRequest(BaseModel):
    file_path: str = ""   # focus file (optional)
    symbol: str = ""      # focus symbol (optional)
    max_files: int = 60


@router.post("/repo/context")
def build_context(body: ContextRequest, root: str = Query(None)):
    """
    Build a compact repository-context snippet for LLM injection.
    If file_path is given, include its neighbours.  If symbol is given,
    include all files that define it and their dependents.
    """
    graph = _get_graph(root)
    extra_paths: list[str] = []

    if body.file_path:
        nb = graph.neighbours(body.file_path)
        extra_paths = nb["imports"] + nb["imported_by"]

    if body.symbol:
        for f in graph.find_symbol(body.symbol):
            extra_paths.extend(graph.impact_of(f))

    summary = graph.summary_text(max_files=body.max_files)
    extras = []
    for p in list(dict.fromkeys(extra_paths))[:10]:
        node = graph.files.get(p)
        if node:
            extras.append(node.to_dict())

    return {
        "summary": summary,
        "focused_files": extras,
        "total_files": len(graph.files),
    }
