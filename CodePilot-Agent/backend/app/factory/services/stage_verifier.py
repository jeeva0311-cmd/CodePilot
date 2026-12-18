"""
SDLC Stage Readiness Verifier & Stage Selection Normalizer.

Evaluates each SDLC stage against ACTUAL repository files, DB artifacts, AST
syntax validity, test execution results, and security scans — never skipping a
stage merely because a file path exists.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.factory.models import (
    AgentExecution,
    AgentTask,
    ArchitectureDecision,
    BugReport,
    Documentation,
    GeneratedFile,
    Project,
    Requirement,
    TestCase,
)
from app.factory.security import project_root, scan_for_secrets, scan_insecure_patterns

CANONICAL_STAGES: list[str] = [
    "repo_analysis",
    "requirements",
    "architecture",
    "planning",
    "coding",
    "testing",
    "debugging",
    "security",
    "documentation",
    "scoring",
]

SELECTABLE_AGENTS: list[dict[str, str]] = [
    {"stage": "repo_analysis", "agent": "repo_analyzer", "label": "Repo Analysis"},
    {"stage": "requirements", "agent": "product_analyst", "label": "Requirements"},
    {"stage": "architecture", "agent": "architect", "label": "Architecture"},
    {"stage": "planning", "agent": "planner", "label": "Planning"},
    {"stage": "coding", "agent": "coder", "label": "Coding"},
    {"stage": "testing", "agent": "qa", "label": "Testing (QA)"},
    {"stage": "debugging", "agent": "debugger", "label": "Debugging"},
    {"stage": "security", "agent": "security", "label": "Security Review"},
    {"stage": "documentation", "agent": "docs", "label": "Documentation"},
]

STAGE_TO_AGENT: dict[str, str] = {item["stage"]: item["agent"] for item in SELECTABLE_AGENTS}
AGENT_TO_STAGE: dict[str, str] = {
    **{item["stage"]: item["stage"] for item in SELECTABLE_AGENTS},
    **{item["agent"]: item["stage"] for item in SELECTABLE_AGENTS},
    "qa_agent": "testing",
    "docs_agent": "documentation",
    "analysis": "repo_analysis",
    "tests": "testing",
    "debug": "debugging",
    "docs": "documentation",
    "scoring": "scoring",
}

_DEFAULT_GOAL_PREFIX = "Analyze the existing repository architecture, identify bugs, missing features"
_STUB_PATTERNS = [
    re.compile(r"raise\s+NotImplementedError"),
    re.compile(r"#\s*TODO[:\s].*(implement|fix|complete)", re.IGNORECASE),
]


def normalize_stage_list(items: Optional[list[str]]) -> list[str]:
    """Map user-provided stage or agent names into ordered canonical stage names."""
    if not items:
        return []
    mapped = {AGENT_TO_STAGE[x.strip().lower()] for x in items if x and x.strip().lower() in AGENT_TO_STAGE}
    return [s for s in CANONICAL_STAGES if s in mapped]


def _is_generic_import_goal(description: str) -> bool:
    desc = (description or "").strip()
    return (not desc) or desc.startswith(_DEFAULT_GOAL_PREFIX)


def _latest_code_timestamp(files: list[GeneratedFile]):
    code_times = [
        f.updated_at for f in files
        if f.updated_at and not f.path.lower().endswith((".md", ".txt"))
    ]
    return max(code_times) if code_times else None


def _verify_python_sources(files: list[GeneratedFile]) -> tuple[list[str], list[str], list[str]]:
    """Return (source_paths, syntax_errors, stub_findings) for workspace source files."""
    src_paths: list[str] = []
    syntax_errs: list[str] = []
    stubs: list[str] = []

    for f in files:
        pl = f.path.lower()
        if pl.startswith("test") or "/test" in pl or pl.endswith((".md", ".txt", ".json", ".toml", ".yml", ".yaml")):
            continue
        src_paths.append(f.path)
        content = f.content or ""
        if not content.strip():
            stubs.append(f"{f.path}: empty file")
            continue
        if pl.endswith(".py"):
            try:
                ast.parse(content)
            except SyntaxError as exc:
                syntax_errs.append(f"{f.path}:{exc.lineno}: {exc.msg}")
        for pat in _STUB_PATTERNS:
            if pat.search(content):
                stubs.append(f"{f.path}: contains placeholder/NotImplementedError")
                break

    return src_paths, syntax_errs, stubs


def verify_stage_readiness(
    db: Session,
    project: Project,
    stage: str,
    run_pytest_probe: bool = False,
) -> dict[str, Any]:
    """
    Strictly verify whether *stage* already has complete, valid output.
    Returns {stage, agent, completed, valid, reason, evidence}.
    """
    pid = project.id
    agent = STAGE_TO_AGENT.get(stage, stage)
    is_import = getattr(project, "project_mode", "new") == "import"
    generic_goal = _is_generic_import_goal(project.description or "")
    files = db.query(GeneratedFile).filter(GeneratedFile.project_id == pid).all()
    latest_code_ts = _latest_code_timestamp(files)
    ra = getattr(project, "repo_analysis", None) or {}
    scan = ra.get("scan") or {}

    if stage == "repo_analysis":
        if not is_import:
            return {"stage": stage, "agent": agent, "completed": True, "valid": True, "reason": "New project — repo analysis not required", "evidence": {}}
        has_deep = bool(scan) and bool(ra.get("architecture_style")) and (
            "existing_features" in ra or "bugs_detected" in ra or "improvement_opportunities" in ra
        )
        return {
            "stage": stage, "agent": agent,
            "completed": has_deep, "valid": has_deep,
            "reason": "Full repository AST, dependency, test & gap analysis verified" if has_deep else "Full repository analysis not yet completed",
            "evidence": {"file_count": scan.get("file_count", 0)},
        }

    if stage == "requirements":
        reqs = db.query(Requirement).filter(Requirement.project_id == pid).all()
        valid_reqs = [r for r in reqs if (r.title or "").strip() and (r.kind != "functional" or len(r.acceptance_criteria or []) >= 1)]
        if valid_reqs:
            return {
                "stage": stage, "agent": agent,
                "completed": True, "valid": True,
                "reason": f"{len(valid_reqs)} structured requirements with acceptance criteria verified",
                "evidence": {"count": len(valid_reqs)},
            }
        if is_import and generic_goal:
            prd_file = next((f for f in files if Path(f.path).name.upper() in ("REQUIREMENTS.MD", "PRD.MD")), None)
            if prd_file and len((prd_file.content or "").strip()) >= 250 and "##" in (prd_file.content or ""):
                return {
                    "stage": stage, "agent": agent,
                    "completed": True, "valid": True,
                    "reason": f"Structured specification verified in {prd_file.path}",
                    "evidence": {"file": prd_file.path},
                }
        return {
            "stage": stage, "agent": agent,
            "completed": False, "valid": False,
            "reason": "No verified requirements generated for current goal",
            "evidence": {},
        }

    if stage == "architecture":
        arch = db.query(ArchitectureDecision).filter(ArchitectureDecision.project_id == pid).first()
        if arch and (arch.style or "").strip() and len(arch.components or []) >= 1 and len(arch.project_structure or []) >= 1:
            return {
                "stage": stage, "agent": agent,
                "completed": True, "valid": True,
                "reason": f"Architecture decision ({arch.style}) with {len(arch.components or [])} components verified",
                "evidence": {"style": arch.style, "components": len(arch.components or [])},
            }
        if is_import and generic_goal:
            arch_file = next((f for f in files if Path(f.path).name.upper() == "ARCHITECTURE.MD"), None)
            if arch_file and len((arch_file.content or "").strip()) >= 250 and "##" in (arch_file.content or ""):
                return {
                    "stage": stage, "agent": agent,
                    "completed": True, "valid": True,
                    "reason": f"Architecture document verified in {arch_file.path}",
                    "evidence": {"file": arch_file.path},
                }
        return {
            "stage": stage, "agent": agent,
            "completed": False, "valid": False,
            "reason": "Architecture design/review not yet verified",
            "evidence": {},
        }

    if stage == "planning":
        tasks = db.query(AgentTask).filter(AgentTask.project_id == pid).all()
        if tasks:
            return {
                "stage": stage, "agent": agent,
                "completed": True, "valid": True,
                "reason": f"Implementation plan verified ({len(tasks)} task(s))",
                "evidence": {"tasks": len(tasks)},
            }
        return {
            "stage": stage, "agent": agent,
            "completed": False, "valid": False,
            "reason": "No verified task plan exists",
            "evidence": {},
        }

    if stage == "coding":
        src_paths, syntax_errs, stubs = _verify_python_sources(files)
        if not src_paths:
            return {"stage": stage, "agent": agent, "completed": False, "valid": False, "reason": "No source modules present", "evidence": {}}
        if syntax_errs:
            return {"stage": stage, "agent": agent, "completed": False, "valid": False, "reason": f"Syntax errors: {syntax_errs[0]}", "evidence": {"syntax_errors": syntax_errs}}
        if stubs:
            return {"stage": stage, "agent": agent, "completed": False, "valid": False, "reason": f"Incomplete code: {stubs[0]}", "evidence": {"stubs": stubs}}

        tasks = db.query(AgentTask).filter(AgentTask.project_id == pid).all()
        if tasks:
            unfinished = [t for t in tasks if t.status != "completed"]
            if not unfinished:
                return {
                    "stage": stage, "agent": agent,
                    "completed": True, "valid": True,
                    "reason": f"All {len(tasks)} planned coding tasks completed cleanly",
                    "evidence": {"sources": len(src_paths), "tasks": len(tasks)},
                }
            return {
                "stage": stage, "agent": agent,
                "completed": False, "valid": False,
                "reason": f"{len(unfinished)}/{len(tasks)} coding task(s) still pending/failed",
                "evidence": {"unfinished": len(unfinished)},
            }

        # Imported repository with NO prior AgentTasks: never skip if user requested features/fixes or bugs exist
        bugs_detected = ra.get("bugs_detected") or []
        bt = scan.get("baseline_tests") or {}
        if is_import and generic_goal and not bugs_detected and bt.get("ran") and bt.get("failed", 0) == 0 and bt.get("passed", 0) >= 1 and not scan.get("untested_modules"):
            return {
                "stage": stage, "agent": agent,
                "completed": True, "valid": True,
                "reason": f"Existing {len(src_paths)} source file(s) AST-valid with no stubs/bugs and passing baseline tests",
                "evidence": {"sources": len(src_paths), "passed_tests": bt.get("passed", 0)},
            }
        return {
            "stage": stage, "agent": agent,
            "completed": False, "valid": False,
            "reason": "Enhancement/fix coding work required",
            "evidence": {"sources": len(src_paths), "bugs_detected": len(bugs_detected)},
        }

    if stage == "testing":
        open_bugs = db.query(BugReport).filter(BugReport.project_id == pid, BugReport.status.in_(["open", "fixing"])).count()
        if open_bugs > 0:
            return {"stage": stage, "agent": agent, "completed": False, "valid": False, "reason": f"{open_bugs} open bug(s) require verification", "evidence": {"open_bugs": open_bugs}}

        test_cases = db.query(TestCase).filter(TestCase.project_id == pid).all()
        qa_exec = (
            db.query(AgentExecution)
            .filter(AgentExecution.project_id == pid, AgentExecution.stage == "testing", AgentExecution.status == "completed")
            .order_by(AgentExecution.created_at.desc())
            .first()
        )
        # Verify prior QA execution is still fresh vs latest code edits
        if qa_exec and test_cases and (latest_code_ts is None or (qa_exec.created_at and qa_exec.created_at >= latest_code_ts)):
            passed = sum(1 for t in test_cases if t.status == "passed")
            failed = sum(1 for t in test_cases if t.status == "failed")
            if passed >= 1 and failed == 0:
                return {
                    "stage": stage, "agent": agent,
                    "completed": True, "valid": True,
                    "reason": f"Verified {passed}/{len(test_cases)} passing tests after latest code changes",
                    "evidence": {"passed": passed, "total": len(test_cases)},
                }

        # For imported repo before QA runs: optionally verify live baseline pytest + full coverage
        if run_pytest_probe and files:
            from app.factory.agents.qa import QA_Agent
            probe = QA_Agent(pid, db)._run_pytest(pid)
            tests_map = probe.get("tests") or {}
            p_cnt = sum(1 for t in tests_map.values() if t["status"] == "passed")
            f_cnt = sum(1 for t in tests_map.values() if t["status"] == "failed")
            if probe.get("exit_code") == 0 and p_cnt >= 1 and f_cnt == 0 and not scan.get("untested_modules"):
                return {
                    "stage": stage, "agent": agent,
                    "completed": True, "valid": True,
                    "reason": f"Live pytest verified {p_cnt} passing test(s) across all modules",
                    "evidence": {"passed": p_cnt},
                }

        return {
            "stage": stage, "agent": agent,
            "completed": False, "valid": False,
            "reason": "Tests must be generated and verified after coding changes",
            "evidence": {},
        }

    if stage == "debugging":
        open_bugs = db.query(BugReport).filter(BugReport.project_id == pid, BugReport.status.in_(["open", "fixing"])).count()
        if open_bugs > 0:
            return {"stage": stage, "agent": agent, "completed": False, "valid": False, "reason": f"{open_bugs} open bug(s) to fix", "evidence": {"open_bugs": open_bugs}}
        return {"stage": stage, "agent": agent, "completed": True, "valid": True, "reason": "Zero open bugs requiring debugging", "evidence": {"open_bugs": 0}}

    if stage == "security":
        issues = 0
        for f in files:
            txt = f.content or ""
            issues += len(scan_for_secrets(txt)) + len(scan_insecure_patterns(txt))
        if issues > 0:
            return {"stage": stage, "agent": agent, "completed": False, "valid": False, "reason": f"{issues} security finding(s) require audit", "evidence": {"findings": issues}}
        sec_exec = (
            db.query(AgentExecution)
            .filter(AgentExecution.project_id == pid, AgentExecution.stage == "security", AgentExecution.status == "completed")
            .order_by(AgentExecution.created_at.desc())
            .first()
        )
        if sec_exec and (latest_code_ts is None or (sec_exec.created_at and sec_exec.created_at >= latest_code_ts)):
            return {
                "stage": stage, "agent": agent,
                "completed": True, "valid": True,
                "reason": "Security review already completed on latest code with 0 findings",
                "evidence": {"findings": 0},
            }
        return {"stage": stage, "agent": agent, "completed": False, "valid": False, "reason": "Security audit pending for latest code", "evidence": {}}

    if stage == "documentation":
        readme = next((f for f in files if f.path.lower() == "readme.md"), None)
        docs_rows = db.query(Documentation).filter(Documentation.project_id == pid).all()
        docs_exec = (
            db.query(AgentExecution)
            .filter(AgentExecution.project_id == pid, AgentExecution.stage == "documentation", AgentExecution.status == "completed")
            .order_by(AgentExecution.created_at.desc())
            .first()
        )
        readme_ok = bool(readme and len((readme.content or "").strip()) >= 150 and "#" in (readme.content or "") and "todo" not in (readme.content or "").lower())
        fresh = bool(docs_exec and (latest_code_ts is None or (docs_exec.created_at and docs_exec.created_at >= latest_code_ts)))
        if readme_ok and len(docs_rows) >= 3 and fresh:
            return {
                "stage": stage, "agent": agent,
                "completed": True, "valid": True,
                "reason": f"Complete documentation set ({len(docs_rows)} docs + README.md) verified up to date",
                "evidence": {"docs": len(docs_rows)},
            }
        return {
            "stage": stage, "agent": agent,
            "completed": False, "valid": False,
            "reason": "Documentation requires creation or update to reflect latest changes",
            "evidence": {"has_readme": bool(readme), "docs_count": len(docs_rows)},
        }

    return {"stage": stage, "agent": agent, "completed": False, "valid": False, "reason": "Pending final scoring", "evidence": {}}


def verify_all_stages(
    db: Session,
    project: Project,
    execution_mode: str = "auto",
    selected_stages: Optional[list[str]] = None,
    skip_stages: Optional[list[str]] = None,
    checkpoint_completed: Optional[list[str]] = None,
    run_pytest_probe: bool = False,
) -> dict[str, Any]:
    """
    Assess all SDLC stages and compute per-stage execution decisions:
      decision in {'execute', 'skip_verified', 'skip_user', 'skip_not_needed', 'preserve_checkpoint'}
    """
    is_import = getattr(project, "project_mode", "new") == "import"
    sel = set(normalize_stage_list(selected_stages))
    explicit_skip = set(normalize_stage_list(skip_stages))
    cp_done = set(checkpoint_completed or [])

    pipeline_order = [s for s in CANONICAL_STAGES if s != "scoring" and (s != "repo_analysis" or is_import)]
    stages_report: list[dict[str, Any]] = []
    decisions: dict[str, dict[str, Any]] = {}
    to_execute: list[str] = []
    to_skip: list[str] = []

    for stage in pipeline_order:
        verdict = verify_stage_readiness(db, project, stage, run_pytest_probe=run_pytest_probe)
        agent = STAGE_TO_AGENT.get(stage, stage)

        if stage in explicit_skip:
            decision = "skip_user"
            reason = f"Skipped by user ({agent})"
        elif execution_mode == "selected" and sel and stage not in sel:
            decision = "skip_user"
            reason = f"Not selected in custom agent run ({agent})"
        elif stage in cp_done and verdict["valid"]:
            decision = "preserve_checkpoint"
            reason = f"Preserved from checkpoint: {verdict['reason']}"
        elif (
            execution_mode == "auto"
            and stage in ("testing", "security", "documentation")
            and decisions.get("coding", {}).get("decision") == "execute"
        ):
            decision = "execute"
            reason = "Required after planned coding modifications"
        elif execution_mode == "auto" and verdict["completed"] and verdict["valid"]:
            decision = "skip_verified" if stage != "debugging" else "skip_not_needed"
            reason = verdict["reason"]
        else:
            decision = "execute"
            reason = verdict["reason"]

        if decision == "execute":
            to_execute.append(stage)
        else:
            to_skip.append(stage)

        entry = {
            "stage": stage,
            "agent": agent,
            "completed": verdict["completed"],
            "valid": verdict["valid"],
            "decision": decision,
            "reason": reason,
            "evidence": verdict["evidence"],
        }
        stages_report.append(entry)
        decisions[stage] = entry

    return {
        "project_id": project.id,
        "execution_mode": execution_mode,
        "stages": stages_report,
        "decisions": decisions,
        "to_execute": to_execute,
        "to_skip": to_skip,
    }
