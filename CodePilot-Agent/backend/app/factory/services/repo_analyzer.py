"""
Real repository scanner & enhancement analyzer for Factory imported projects.

Combines:
  - AST/regex dependency graph scanning via CodePilot's `RepoScanner`
  - Dependency manifest & entry-point detection
  - Heuristic security & hygiene scans
  - Real baseline pytest probe when Python tests already exist
  - Structured LLM diagnosis of missing features, bugs, technical debt & improvements
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.factory.agents.llm_client import llm_client
from app.factory.models import GeneratedFile, Project, ProjectMemory
from app.factory.security import (
    project_root,
    scan_for_secrets,
    scan_insecure_patterns,
)
from app.repo.scanner import RepoScanner

logger = logging.getLogger("forgeflow.repo_analyzer")


def _extract_dependencies(ws: Path) -> dict[str, list[str]]:
    deps: dict[str, list[str]] = {}
    req_txt = ws / "requirements.txt"
    if req_txt.exists():
        lines = [
            ln.strip() for ln in req_txt.read_text(encoding="utf-8", errors="ignore").splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        deps["requirements.txt"] = lines[:50]

    pkg_json = ws / "package.json"
    if pkg_json.exists():
        try:
            pj = json.loads(pkg_json.read_text(encoding="utf-8", errors="ignore"))
            all_js = list((pj.get("dependencies") or {}).keys()) + [
                f"{k} (dev)" for k in (pj.get("devDependencies") or {}).keys()
            ]
            deps["package.json"] = all_js[:50]
        except Exception:
            pass

    pyproject = ws / "pyproject.toml"
    if pyproject.exists():
        txt = pyproject.read_text(encoding="utf-8", errors="ignore")
        deps["pyproject.toml"] = [ln.strip() for ln in txt.splitlines() if "=" in ln or ln.strip().startswith('"')][:30]

    return deps


def _run_baseline_pytest(ws: Path) -> dict[str, Any]:
    """Run existing pytest suite if test files exist to discover current baseline health."""
    test_files = [
        p for p in ws.rglob("test_*.py")
        if "__pycache__" not in p.parts and ".venv" not in p.parts and "venv" not in p.parts
    ] + [
        p for p in ws.rglob("*_test.py")
        if "__pycache__" not in p.parts and ".venv" not in p.parts and "venv" not in p.parts
    ]
    if not test_files:
        return {"ran": False, "passed": 0, "failed": 0, "summary": "No existing Python tests detected"}

    env = os.environ.copy()
    paths = [str(ws)]
    if (ws / "src").is_dir():
        paths.append(str(ws / "src"))
    env["PYTHONPATH"] = os.pathsep.join(paths)

    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-v", "--tb=short"],
            cwd=str(ws),
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )
        out = (proc.stdout + "\n" + proc.stderr).strip()
        passed = failed = 0
        for line in out.splitlines():
            if " PASSED" in line:
                passed += 1
            elif " FAILED" in line or " ERROR" in line:
                failed += 1
        return {
            "ran": True,
            "exit_code": proc.returncode,
            "passed": passed,
            "failed": failed,
            "output": out[:2500],
            "summary": f"Baseline pytest exit={proc.returncode}, passed={passed}, failed={failed}",
        }
    except Exception as exc:
        return {"ran": False, "passed": 0, "failed": 0, "summary": f"Baseline pytest error: {exc}"}


def scan_repository(ws_path: Path, run_tests: bool = True) -> dict[str, Any]:
    """Perform real static & dynamic inspection of the workspace repository."""
    scanner = RepoScanner(str(ws_path))
    graph = scanner.build()

    languages: dict[str, int] = {}
    all_files: list[str] = []
    entry_points: list[str] = []
    test_files: list[str] = []
    heuristic_issues: list[dict] = []
    untested_modules: list[str] = []

    for f in sorted(ws_path.rglob("*")):
        if not f.is_file():
            continue
        if any(part in {"__pycache__", ".git", "node_modules", ".venv", "venv", ".pytest_cache"} for part in f.parts):
            continue
        rel = str(f.relative_to(ws_path)).replace("\\", "/")
        all_files.append(rel)

        name_l = f.name.lower()
        if name_l in {"main.py", "app.py", "server.py", "cli.py", "index.js", "index.ts", "app.js", "manage.py"}:
            entry_points.append(rel)
        if name_l.startswith("test_") or name_l.endswith("_test.py") or ".test." in name_l or ".spec." in name_l or "/tests/" in f"/{rel}":
            test_files.append(rel)

        try:
            text = f.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            text = ""

        for sec in scan_for_secrets(text):
            heuristic_issues.append({"file": rel, "severity": "critical", "issue": "Potential exposed secret", "line": sec["line"]})
        for pat in scan_insecure_patterns(text):
            heuristic_issues.append({"file": rel, "severity": "high", "issue": pat["issue"], "line": pat["line"]})

    for rel, node in graph.files.items():
        languages[node.language] = languages.get(node.language, 0) + 1
        base_stem = Path(rel).stem
        if node.language == "python" and not (
            Path(rel).name.startswith("test_") or Path(rel).name == "__init__.py"
        ):
            if not any(base_stem in tf for tf in test_files):
                untested_modules.append(rel)

    ranked_impact = sorted(
        (
            {
                "path": node.path,
                "language": node.language,
                "classes": node.classes,
                "functions": node.functions,
                "imports": node.local_deps,
                "imported_by": graph.impact_of(node.path),
            }
            for node in graph.files.values()
        ),
        key=lambda item: len(item["imported_by"]),
        reverse=True,
    )

    deps = _extract_dependencies(ws_path)
    baseline_tests = _run_baseline_pytest(ws_path) if run_tests else {"ran": False, "passed": 0, "failed": 0, "summary": "Skipped"}

    return {
        "file_count": len(all_files),
        "files": all_files,
        "languages": languages,
        "primary_language": max(languages.items(), key=lambda kv: kv[1])[0] if languages else "unknown",
        "dependencies": deps,
        "entry_points": entry_points,
        "test_files": test_files,
        "untested_modules": untested_modules[:20],
        "has_readme": any(f.lower().startswith("readme") for f in all_files),
        "heuristic_issues": heuristic_issues[:25],
        "graph_summary": graph.summary_text(max_files=50),
        "modules": ranked_impact[:40],
        "baseline_tests": baseline_tests,
    }


_ANALYSIS_SYSTEM = """You are a Principal Software Architect analyzing an existing repository before enhancing it.
Examine the repository structure, dependency graph, key source files, baseline test results, and the user's goal.

Respond with ONLY a valid JSON object (no markdown fences):
{
  "summary": "concise 1-paragraph summary of what the current codebase actually does",
  "architecture_style": "e.g. modular CLI, Flask API, Python library, monolithic script",
  "existing_features": ["concrete implemented features found in the code"],
  "missing_features": ["gaps vs user's enhancement goal or missing essential capabilities"],
  "bugs_detected": ["concrete bugs, broken edge cases, or failing baseline tests"],
  "technical_debt": ["tight coupling, missing error handling, hardcoded config, missing tests, etc."],
  "improvement_opportunities": ["prioritized actionable improvements"],
  "risk_areas": ["existing modules or interfaces imported widely that must stay backward-compatible"],
  "recommended_changes": [
    {"path": "relative/path.py", "action": "modify|create|test|fix", "reason": "what and why"}
  ]
}

Rules:
- Base EVERY finding strictly on the actual scanned files and contents provided.
- Never invent non-existent files or pretend features are missing if already implemented.
- Respond ONLY with the JSON object."""


def analyze_repository(db: Session, project: Project, run_tests: bool = True) -> dict[str, Any]:
    """Run full static/dynamic scan + LLM analysis and persist `project.repo_analysis`."""
    ws = project_root(project.id)
    scan = scan_repository(ws, run_tests=run_tests)

    # Collect compact file contents from key workspace files for grounded LLM inspection
    db_files = (
        db.query(GeneratedFile)
        .filter(GeneratedFile.project_id == project.id)
        .order_by(GeneratedFile.path.asc())
        .all()
    )
    # Prioritize entry points, manifests, and most-imported modules
    priority_paths = set(scan.get("entry_points", []) + list(scan.get("dependencies", {}).keys()))
    priority_paths.update(m["path"] for m in scan.get("modules", [])[:8])
    ordered_files = sorted(db_files, key=lambda f: (0 if f.path in priority_paths else 1, len(f.content or "")))

    code_context_parts: list[str] = []
    budget = 14000
    used = 0
    for f in ordered_files:
        snippet = (f.content or "")[:1800]
        block = f"\n===== {f.path} ({f.language}) =====\n{snippet}\n"
        if used + len(block) > budget and code_context_parts:
            break
        code_context_parts.append(block)
        used += len(block)

    prompt = (
        f"Project name: {project.name}\n"
        f"User enhancement goal: {project.description}\n\n"
        f"Scanned structure & imports:\n{scan['graph_summary']}\n\n"
        f"Dependencies: {json.dumps(scan['dependencies'])}\n"
        f"Entry points: {scan['entry_points']}\n"
        f"Existing test files: {scan['test_files']}\n"
        f"Modules lacking unit tests: {scan['untested_modules']}\n"
        f"Heuristic security findings: {json.dumps(scan['heuristic_issues'][:10])}\n"
        f"Baseline test run: {json.dumps(scan['baseline_tests'])}\n\n"
        f"Repository file contents:\n{''.join(code_context_parts)}\n\n"
        "Analyze this existing codebase and return the structured JSON diagnosis."
    )

    llm_insights: dict[str, Any] = {}
    try:
        parsed, _, _ = llm_client.chat_json(
            messages=[
                {"role": "system", "content": _ANALYSIS_SYSTEM},
                {"role": "user", "content": prompt},
            ],
            temperature=0.2,
            task_type="planning",
        )
        llm_insights = parsed
    except Exception as exc:
        logger.warning(f"LLM repository analysis degraded to deterministic scan ({exc})")
        bugs = []
        if scan["baseline_tests"].get("failed", 0) > 0:
            bugs.append(f"Baseline pytest failures: {scan['baseline_tests']['failed']} failing test(s)")
        for hi in scan["heuristic_issues"][:5]:
            bugs.append(f"{hi['file']}:{hi['line']} — {hi['issue']}")
        debt = [f"Module '{m}' lacks unit tests" for m in scan["untested_modules"][:6]]
        if not scan["has_readme"]:
            debt.append("Missing README documentation")
        llm_insights = {
            "summary": f"Existing {scan['primary_language']} repository with {scan['file_count']} file(s).",
            "architecture_style": "modular",
            "existing_features": [f"{m['path']} ({', '.join((m['classes'] + m['functions'])[:4])})" for m in scan["modules"][:6]],
            "missing_features": [f"Enhancement requested: {project.description[:200]}"],
            "bugs_detected": bugs,
            "technical_debt": debt,
            "improvement_opportunities": ["Add unit tests for untested modules", "Address requested enhancements safely"],
            "risk_areas": [m["path"] for m in scan["modules"][:4] if m["imported_by"]],
            "recommended_changes": [],
        }

    analysis = {
        "scan": {
            "file_count": scan["file_count"],
            "primary_language": scan["primary_language"],
            "languages": scan["languages"],
            "dependencies": scan["dependencies"],
            "entry_points": scan["entry_points"],
            "test_files": scan["test_files"],
            "untested_modules": scan["untested_modules"],
            "has_readme": scan["has_readme"],
            "heuristic_issues": scan["heuristic_issues"],
            "baseline_tests": scan["baseline_tests"],
            "graph_summary": scan["graph_summary"],
            "risk_modules": [m for m in scan["modules"][:10] if m["imported_by"]],
        },
        **llm_insights,
    }

    project.repo_analysis = analysis
    db.commit()

    # Persist concise summary into ProjectMemory so every downstream agent sees it
    db.query(ProjectMemory).filter(
        ProjectMemory.project_id == project.id,
        ProjectMemory.memory_type == "repo_scan",
    ).delete()
    db.add(ProjectMemory(
        project_id=project.id,
        memory_type="repo_scan",
        key="existing_codebase_summary",
        content=json.dumps({
            "summary": analysis.get("summary", ""),
            "primary_language": scan["primary_language"],
            "existing_files": scan["files"][:50],
            "missing_features": analysis.get("missing_features", []),
            "bugs_detected": analysis.get("bugs_detected", []),
            "technical_debt": analysis.get("technical_debt", []),
            "risk_areas": analysis.get("risk_areas", []),
        })[:4000],
        created_by="repo_analyzer",
    ))
    db.commit()

    return analysis
