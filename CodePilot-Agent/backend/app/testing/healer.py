"""
Autonomous Bug Detection, Root-Cause Diagnosis & Self-Healing Repair Engine.

Analyzes captured failure evidence (screenshots, console/JS errors, failed
network requests, layout issues, stack traces), classifies severity & root
cause, detects human-intervention blockers, proposes & applies sandboxed patches
with syntax checks and automatic rollback if regression checks fail.
"""
from __future__ import annotations

import ast
import difflib
import json
import logging
import re
from pathlib import Path
from typing import Any, Optional

from app.agent.llm_client import llm_client
from app.config import settings
from app.repo.scanner import RepoScanner
from app.security.sandbox import is_protected_path, validate_path

logger = logging.getLogger("codepilot.testing.healer")

_HUMAN_BLOCKER_PATTERNS = [
    (re.compile(r"(API key not configured|OPENAI_API_KEY|GROQ_API_KEY|GEMINI_API_KEY)", re.I),
     "Missing or unconfigured LLM API key requires human configuration."),
    (re.compile(r"(Executable doesn't exist|msedge.*not found|browserType\.launch)", re.I),
     "Playwright browser binary unavailable on host; requires browser installation."),
    (re.compile(r"(PermissionError|WinError 5|Access is denied)", re.I),
     "OS permission restriction blocked execution; requires human permission."),
    (re.compile(r"(quota.*exhausted|insufficient_quota|account_deactivated)", re.I),
     "External LLM account quota/billing exhausted; requires human billing/key update."),
]

_PATH_HINT_RE = re.compile(r"([A-Za-z0-9_./\\-]+\.(?:py|js|html|css))")


def default_codebase_root() -> Path:
    return Path(__file__).resolve().parents[3]


def classify_failure(case_data: dict[str, Any]) -> dict[str, Any]:
    """Classify failure root cause category, severity, and whether a human blocker exists."""
    err = (case_data.get("error_message") or "") + "\n" + (case_data.get("stack_trace") or "")
    console_errs = case_data.get("console_errors") or []
    net_fails = case_data.get("network_failures") or []
    layout_issues = case_data.get("layout_issues") or []
    combined = f"{err}\n{' '.join(console_errs)}\n{json.dumps(net_fails)}"

    for pat, blocker_msg in _HUMAN_BLOCKER_PATTERNS:
        if pat.search(combined):
            return {
                "blocker": True,
                "category": "human_blocker",
                "severity": "critical",
                "summary": blocker_msg,
            }

    if any(isinstance(n, dict) and int(n.get("status") or 0) >= 500 for n in net_fails) or "Traceback" in err:
        sev = "critical"
        cat = "backend_server_error"
    elif "auth" in (case_data.get("name") or "").lower() or "401" in combined or "403" in combined:
        sev = "critical"
        cat = "auth_or_authorization_error"
    elif console_errs or case_data.get("suite") == "frontend":
        sev = "high"
        cat = "frontend_ui_or_js_error" if not layout_issues else "responsive_layout_issue"
    elif net_fails:
        sev = "high"
        cat = "api_integration_error"
    else:
        sev = case_data.get("severity") or "medium"
        if sev == "info":
            sev = "medium"
        cat = "functional_assertion_failure"

    return {
        "blocker": False,
        "category": cat,
        "severity": sev,
        "summary": (case_data.get("error_message") or "Test failure")[:300],
    }


def _collect_candidate_files(case_data: dict[str, Any], repo_root: Path, max_files: int = 5) -> dict[str, str]:
    """Extract relevant source snippets referenced in tracebacks/logs or matching suite."""
    blob = "\n".join([
        case_data.get("error_message") or "",
        case_data.get("stack_trace") or "",
        "\n".join(case_data.get("console_errors") or []),
        json.dumps(case_data.get("network_failures") or []),
    ])

    candidates: list[str] = []
    for m in _PATH_HINT_RE.findall(blob):
        norm = m.replace("\\", "/").lstrip("./")
        for prefix in ("backend/", "frontend/"):
            idx = norm.find(prefix)
            if idx != -1:
                candidates.append(norm[idx:])
                break
        else:
            candidates.append(norm)

    # Also consult RepoScanner index if helpful
    if len(candidates) < 2:
        try:
            graph = RepoScanner(str(repo_root)).build()
            name_tokens = [t for t in re.split(r"[_\W]+", case_data.get("name") or "") if len(t) > 3]
            for fpath in graph.files:
                if any(tok in fpath.lower() for tok in name_tokens):
                    candidates.append(fpath)
        except Exception:
            pass

    snippets: dict[str, str] = {}
    seen: set[str] = set()
    for rel in candidates:
        if rel in seen:
            continue
        seen.add(rel)
        try:
            target = validate_path(rel, str(repo_root))
            if not target.is_file():
                continue
            protected, _ = is_protected_path(target, str(repo_root))
            if protected:
                continue
            txt = target.read_text(encoding="utf-8", errors="ignore")
            snippets[str(target.relative_to(repo_root)).replace("\\", "/")] = txt[:4500]
            if len(snippets) >= max_files:
                break
        except Exception:
            continue
    return snippets


def diagnose_and_propose_fix(
    case_data: dict[str, Any],
    repo_root: Path,
) -> dict[str, Any]:
    """
    Use deterministic classification + LLM debugging agent to diagnose root cause
    and propose concrete edits.
    """
    cls = classify_failure(case_data)
    if cls["blocker"]:
        return {
            "blocker": True,
            "severity": cls["severity"],
            "category": cls["category"],
            "root_cause": cls["summary"],
            "proposed_fix": "Requires human action before automated repair can proceed.",
            "edits": [],
        }

    snippets = _collect_candidate_files(case_data, repo_root)
    if not settings.api_key_configured:
        return {
            "blocker": True,
            "severity": cls["severity"],
            "category": cls["category"],
            "root_cause": f"{cls['summary']} (No LLM key available to generate autonomous patch)",
            "proposed_fix": "Configure GROQ_API_KEY or GEMINI_API_KEY to enable autonomous LLM patching.",
            "edits": [],
        }

    files_block = "\n\n".join(f"--- {p} ---\n{c}" for p, c in snippets.items()) or "(no direct source snippets extracted)"
    prompt = (
        f"You are an autonomous Principal Engineer repairing a failed E2E test.\n\n"
        f"Test Case: {case_data.get('name')} (suite={case_data.get('suite')}, category={cls['category']})\n"
        f"Error Message: {case_data.get('error_message')}\n"
        f"Stack Trace:\n{(case_data.get('stack_trace') or '')[:1800]}\n"
        f"Console/JS Errors: {json.dumps(case_data.get('console_errors') or [])}\n"
        f"Network Failures: {json.dumps(case_data.get('network_failures') or [])}\n"
        f"Layout Issues: {json.dumps(case_data.get('layout_issues') or [])}\n\n"
        f"Candidate Source Files:\n{files_block}\n\n"
        "Respond ONLY with valid JSON:\n"
        "{\n"
        '  "root_cause": "concise technical root cause",\n'
        '  "severity": "critical|high|medium|low",\n'
        '  "proposed_fix": "short summary of minimal fix",\n'
        '  "blocker": false,\n'
        '  "edits": [\n'
        '    {"path": "relative/path", "old_string": "exact snippet to replace", "new_string": "fixed snippet"}\n'
        "  ]\n"
        "}\n"
        "Rules: Only propose exact minimal edits inside candidate files; leave edits empty if unfixable by code."
    )

    try:
        res = llm_client.chat(
            messages=[{"role": "user", "content": prompt}],
            max_tokens=1600,
            temperature=0.1,
            task_type="debugging",
        )
        raw = (res.get("content") or "{}").strip()
        if raw.startswith("```"):
            parts = raw.split("```")
            raw = parts[1] if len(parts) > 1 else raw
            if raw.startswith("json"):
                raw = raw[4:]
        s_idx, e_idx = raw.find("{"), raw.rfind("}")
        if s_idx != -1 and e_idx > s_idx:
            raw = raw[s_idx:e_idx + 1]
        data = json.loads(raw)
        return {
            "blocker": bool(data.get("blocker", False)),
            "severity": data.get("severity") or cls["severity"],
            "category": cls["category"],
            "root_cause": str(data.get("root_cause") or cls["summary"])[:1000],
            "proposed_fix": str(data.get("proposed_fix") or "")[:1000],
            "edits": list(data.get("edits") or [])[:5],
        }
    except Exception as exc:
        logger.warning(f"LLM diagnosis failed for {case_data.get('name')}: {exc}")
        return {
            "blocker": False,
            "severity": cls["severity"],
            "category": cls["category"],
            "root_cause": cls["summary"],
            "proposed_fix": f"Automated diagnosis encountered an error: {exc}",
            "edits": [],
        }


def apply_edits_transactionally(
    edits: list[dict[str, str]],
    repo_root: Path,
) -> dict[str, Any]:
    """
    Validate and apply proposed edits inside *repo_root*.
    Snapshots original contents for rollback and runs Python AST syntax validation.
    """
    if not edits:
        return {"applied": False, "reason": "No edits proposed", "snapshots": {}, "files": [], "diff": ""}

    snapshots: dict[str, str] = {}
    modified_files: list[str] = []
    diffs: list[str] = []

    try:
        for ed in edits:
            rel = str(ed.get("path") or "").replace("\\", "/").lstrip("/")
            old_s = ed.get("old_string")
            new_s = ed.get("new_string")
            if not rel or old_s is None or new_s is None:
                raise ValueError(f"Malformed edit entry: {ed}")

            target = validate_path(rel, str(repo_root))
            protected, reason = is_protected_path(target, str(repo_root))
            if protected:
                raise ValueError(reason)
            if not target.is_file():
                raise ValueError(f"Target file does not exist: {rel}")

            rel_key = str(target.relative_to(repo_root)).replace("\\", "/")
            before = snapshots.get(rel_key)
            if before is None:
                before = target.read_text(encoding="utf-8")
                snapshots[rel_key] = before
            current = target.read_text(encoding="utf-8")

            if old_s not in current:
                raise ValueError(f"old_string not found verbatim in {rel_key}")

            after = current.replace(old_s, new_s, 1)
            if target.suffix.lower() == ".py":
                ast.parse(after)

            target.write_text(after, encoding="utf-8")
            if rel_key not in modified_files:
                modified_files.append(rel_key)

            udiff = "".join(difflib.unified_diff(
                current.splitlines(keepends=True),
                after.splitlines(keepends=True),
                fromfile=f"a/{rel_key}",
                tofile=f"b/{rel_key}",
            ))
            if udiff:
                diffs.append(udiff)

        return {
            "applied": True,
            "reason": f"Applied edits to {len(modified_files)} file(s)",
            "snapshots": snapshots,
            "files": modified_files,
            "diff": "\n".join(diffs)[:8000],
        }
    except Exception as exc:
        rollback_snapshots(snapshots, repo_root)
        return {
            "applied": False,
            "reason": str(exc),
            "snapshots": {},
            "files": [],
            "diff": "",
        }


def rollback_snapshots(snapshots: dict[str, str], repo_root: Path):
    """Restore original file contents on syntax/regression failure."""
    for rel_key, original in snapshots.items():
        try:
            target = validate_path(rel_key, str(repo_root))
            target.write_text(original, encoding="utf-8")
        except Exception as exc:
            logger.error(f"Rollback failed for {rel_key}: {exc}")
