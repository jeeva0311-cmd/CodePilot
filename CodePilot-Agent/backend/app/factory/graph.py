"""
Intelligent, flexible LangGraph StateGraph workflow for ForgeFlow AI (Factory).

Supports:
  - Repository analysis & verified stage readiness detection (`assess_stages`)
  - Auto-skip of verified completed stages (never skipping solely on file presence)
  - User agent selection (`execution_mode`: `auto` | `sequential` | `selected`, `skip_stages`)
  - Safe stop-at-stage / mid-run stop + SQLite checkpoint resume (`forgeflow_checkpoints.db`)
  - Conditional failure routing to `debugging` or `replanning` while preserving completed work
"""
from __future__ import annotations

import ast
import logging
from datetime import datetime
from pathlib import Path
from typing import Any, Optional, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph

from app.agent.checkpointer import SqliteCheckpointSaver
from app.factory.config import settings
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
    Workflow,
)
from app.factory.services.event_bus import event_bus
from app.factory.services.stage_verifier import CANONICAL_STAGES, STAGE_TO_AGENT, verify_all_stages

logger = logging.getLogger("forgeflow.graph")

MAX_DEBUG_RETRIES: int = settings.MAX_DEBUG_RETRIES
MAX_REPLANS: int = 1

_FACTORY_CHECKPOINTER: Optional[SqliteCheckpointSaver] = None


def get_factory_checkpointer() -> SqliteCheckpointSaver:
    global _FACTORY_CHECKPOINTER
    if _FACTORY_CHECKPOINTER is None:
        cp_path = Path(settings.DATABASE_PATH).with_name("forgeflow_checkpoints.db")
        _FACTORY_CHECKPOINTER = SqliteCheckpointSaver(cp_path)
    return _FACTORY_CHECKPOINTER


class FactoryGraphState(TypedDict, total=False):
    project_id: str
    project_mode: str           # "new" | "import"
    execution_mode: str         # "auto" | "sequential" | "selected"
    selected_stages: list[str]
    skip_stages: list[str]
    stop_after_stage: str
    analysis_complete: bool
    current_stage: str
    completed_stages: list[str]
    skipped_stages: list[str]
    stage_decisions: dict[str, dict[str, Any]]
    stage_order: list[str]
    requirements_count: int
    architecture_style: str
    task_count: int
    files_written: list[str]
    tests_passed: int
    tests_failed: int
    open_bugs: int
    debug_attempts: int
    max_debug_retries: int
    replan_attempts: int
    max_replans: int
    failed_stage: str
    failure_reason: str
    needs_replan: bool
    security_findings: int
    docs_count: int
    quality_score: float
    quality_breakdown: dict[str, Any]
    status: str                 # "running" | "stopped" | "completed" | "failed" | "cancelled"
    error: str


def _ctx(config: RunnableConfig) -> dict[str, Any]:
    return config.get("configurable") or {}


def _emit(project_id: str, event_type: str, data: dict):
    event_bus.publish(project_id, event_type, data)


def _merge_unique(existing: Optional[list[str]], stage: str) -> list[str]:
    out = list(existing or [])
    if stage and stage not in out:
        out.append(stage)
    return out


def _set_workflow(db, project_id: str, **fields):
    wf = db.query(Workflow).filter(Workflow.project_id == project_id).first()
    if wf:
        for k, v in fields.items():
            setattr(wf, k, v)
        db.commit()


def _mark_failed(db, project_id: str, error: str) -> dict:
    project = db.query(Project).filter(Project.id == project_id).first()
    if project:
        project.status = "failed"
        db.commit()
    _set_workflow(db, project_id, status="failed", error=error)
    _emit(project_id, "workflow_failed", {"message": error, "terminal": True})
    return {"status": "failed", "error": error}


def _mark_cancelled(db, project_id: str) -> dict:
    project = db.query(Project).filter(Project.id == project_id).first()
    if project:
        project.status = "cancelled"
        db.commit()
    _set_workflow(db, project_id, status="cancelled")
    _emit(project_id, "workflow_cancelled", {"message": "Workflow cancelled by user", "terminal": True})
    return {"status": "cancelled"}


def _mark_stopped(db, project_id: str, stage: str, completed_stages: Optional[list[str]] = None) -> dict:
    project = db.query(Project).filter(Project.id == project_id).first()
    if project:
        project.status = "stopped"
        db.commit()
    _set_workflow(db, project_id, status="stopped", current_stage=stage)
    _emit(project_id, "workflow_stopped", {
        "stage": stage,
        "message": f"Workflow stopped after '{stage}' (checkpoint saved for resume)",
        "terminal": True,
    })
    out: dict[str, Any] = {"status": "stopped", "current_stage": stage}
    if completed_stages is not None:
        out["completed_stages"] = completed_stages
    return out


def _check_controls(db, project_id: str, wait_if_paused, should_cancel, should_stop=None, current_stage: str = "") -> Optional[dict]:
    if wait_if_paused:
        wait_if_paused(project_id)
    if should_cancel and should_cancel(project_id):
        return _mark_cancelled(db, project_id)
    if should_stop and should_stop(project_id):
        return _mark_stopped(db, project_id, current_stage or "stopped")
    return None


def _record_skip_event(db, pid: str, stage: str, info: dict):
    agent = info.get("agent") or STAGE_TO_AGENT.get(stage, stage)
    decision = info.get("decision", "skipped")
    reason = info.get("reason", "Skipped")
    db.add(AgentExecution(
        project_id=pid,
        stage=stage,
        agent_name=agent,
        action=decision,
        input_summary=f"mode decision for {stage}",
        output_summary=f"[{decision}] {reason}"[:500],
        output={"decision": decision, "reason": reason, "evidence": info.get("evidence", {})},
        status="skipped",
        handoff_to="next",
        duration_seconds=0.0,
    ))
    db.commit()
    _emit(pid, "stage_skipped", {"stage": stage, "agent": agent, "decision": decision, "reason": reason})


def build_forgeflow_graph(checkpointer=None):
    """Build and compile the flexible LangGraph StateGraph for the ForgeFlow SDLC factory."""
    from app.factory.agents.product_analyst import ProductAnalystAgent
    from app.factory.agents.architect import ArchitectureAgent
    from app.factory.agents.planner import PlanningAgent
    from app.factory.agents.coder import CodingAgent
    from app.factory.agents.qa import QA_Agent
    from app.factory.agents.debugger import DebuggingAgent
    from app.factory.agents.security import SecurityAgent
    from app.factory.agents.docs import DocumentationAgent

    def repo_analysis_node(state: FactoryGraphState, config: RunnableConfig) -> dict:
        import time as _time
        from app.factory.services.repo_analyzer import analyze_repository

        c = _ctx(config)
        db = c["db"]
        pid = state["project_id"]
        if stop := _check_controls(db, pid, c.get("wait_if_paused"), c.get("should_cancel"), c.get("should_stop"), "repo_analysis"):
            return stop
        project = db.query(Project).filter(Project.id == pid).first()
        if not project:
            return _mark_failed(db, pid, "Project not found")

        t0 = _time.time()
        _set_workflow(db, pid, current_stage="repo_analysis", status="running")
        _emit(pid, "stage_started", {
            "stage": "repo_analysis",
            "message": "Stage 0: Scanning & analyzing existing repository…",
        })
        analysis = analyze_repository(db, project, run_tests=True)
        scan = analysis.get("scan") or {}
        summary = (
            f"Analyzed {scan.get('file_count', 0)} file(s) ({scan.get('primary_language', 'unknown')}): "
            f"{len(analysis.get('bugs_detected') or [])} bugs, "
            f"{len(analysis.get('missing_features') or [])} missing features, "
            f"{len(analysis.get('technical_debt') or [])} debt items."
        )
        db.add(AgentExecution(
            project_id=pid,
            stage="repo_analysis",
            agent_name="repo_analyzer",
            action="analyze_repository",
            input_summary=f"{project.source_type}: {project.source_path}",
            output_summary=summary[:500],
            output={
                "file_count": scan.get("file_count", 0),
                "primary_language": scan.get("primary_language", "unknown"),
                "bugs_detected": len(analysis.get("bugs_detected") or []),
                "missing_features": len(analysis.get("missing_features") or []),
                "technical_debt": len(analysis.get("technical_debt") or []),
            },
            status="completed",
            handoff_to="assess_stages",
            duration_seconds=round(_time.time() - t0, 3),
        ))
        db.commit()
        _emit(pid, "analysis_completed", {"message": summary})
        comp = _merge_unique(state.get("completed_stages"), "repo_analysis")
        if state.get("stop_after_stage") == "repo_analysis":
            return {
                "analysis_complete": True,
                **_mark_stopped(db, pid, "repo_analysis", comp),
            }
        return {
            "current_stage": "repo_analysis",
            "completed_stages": comp,
            "analysis_complete": True,
            "status": "running",
        }

    def assess_stages_node(state: FactoryGraphState, config: RunnableConfig) -> dict:
        c = _ctx(config)
        db = c["db"]
        pid = state["project_id"]
        if stop := _check_controls(db, pid, c.get("wait_if_paused"), c.get("should_cancel"), c.get("should_stop"), "assess_stages"):
            return stop
        project = db.query(Project).filter(Project.id == pid).first()
        if not project:
            return _mark_failed(db, pid, "Project not found")

        exec_mode = state.get("execution_mode") or "auto"
        selected = state.get("selected_stages") or []
        skip_list = state.get("skip_stages") or []
        cp_completed = state.get("completed_stages") or []

        assessment = verify_all_stages(
            db,
            project,
            execution_mode=exec_mode,
            selected_stages=selected,
            skip_stages=skip_list,
            checkpoint_completed=cp_completed,
            run_pytest_probe=(getattr(project, "project_mode", "new") == "import"),
        )
        decisions = assessment["decisions"]
        to_execute = assessment["to_execute"]
        to_skip = assessment["to_skip"]

        # Do not duplicate repo_analysis here since it ran prior (if needed)
        if "repo_analysis" in decisions and "repo_analysis" in cp_completed:
            decisions["repo_analysis"]["decision"] = "completed"

        prev_decisions = state.get("stage_decisions") or {}
        for st in to_skip:
            if st == "debugging":
                continue  # debugging is conditional on open bugs, not a skipped sequential step unless user explicitly skipped it
            info = decisions.get(st, {})
            if st in skip_list or info.get("decision") in ("skip_verified", "skip_user", "preserve_checkpoint"):
                # Only log skip timeline entry if decision changed or not yet logged this pass
                if prev_decisions.get(st, {}).get("decision") != info.get("decision"):
                    _record_skip_event(db, pid, st, info)

        _set_workflow(
            db,
            pid,
            execution_mode=exec_mode,
            stage_decisions=decisions,
            skipped_stages=[s for s in to_skip if s != "debugging" or s in skip_list],
        )
        _emit(pid, "stages_assessed", {
            "execution_mode": exec_mode,
            "to_execute": to_execute,
            "to_skip": [s for s in to_skip if s != "debugging" or s in skip_list],
        })

        return {
            "stage_decisions": decisions,
            "skipped_stages": [s for s in to_skip if s != "debugging" or s in skip_list],
            "stage_order": to_execute,
            "status": "running",
        }

    def requirements_node(state: FactoryGraphState, config: RunnableConfig) -> dict:
        c = _ctx(config)
        db = c["db"]
        pid = state["project_id"]
        if stop := _check_controls(db, pid, c.get("wait_if_paused"), c.get("should_cancel"), c.get("should_stop"), "requirements"):
            return stop
        project = db.query(Project).filter(Project.id == pid).first()
        if not project:
            return _mark_failed(db, pid, "Project not found")

        _set_workflow(db, pid, current_stage="requirements", status="running")
        _emit(pid, "stage_started", {"stage": "requirements", "message": "Stage 1: Requirements analysis"})
        analyst = ProductAnalystAgent(pid, db)
        res = analyst.execute(project)
        if not res.get("success"):
            return _mark_failed(db, pid, res.get("summary", "requirements failed"))
        reqs_count = db.query(Requirement).filter(Requirement.project_id == pid).count()
        comp = _merge_unique(state.get("completed_stages"), "requirements")
        return {
            "current_stage": "requirements",
            "completed_stages": comp,
            "requirements_count": reqs_count,
            "status": "running",
        }

    def requirements_approval_node(state: FactoryGraphState, config: RunnableConfig) -> dict:
        c = _ctx(config)
        db = c["db"]
        pid = state["project_id"]
        _set_workflow(db, pid, status="running", current_stage="requirements_approval")
        reqs = db.query(Requirement).filter(Requirement.project_id == pid).all()
        for r in reqs:
            r.approved = "approved"
        db.commit()
        _emit(pid, "approval_resolved", {
            "gate": "requirements",
            "decision": "approved",
            "message": f"Requirements auto-approved ({len(reqs)} items). Review them in the UI.",
        })
        if state.get("stop_after_stage") == "requirements":
            return _mark_stopped(db, pid, "requirements")
        return {"current_stage": "requirements_approval"}

    def architecture_node(state: FactoryGraphState, config: RunnableConfig) -> dict:
        c = _ctx(config)
        db = c["db"]
        pid = state["project_id"]
        if stop := _check_controls(db, pid, c.get("wait_if_paused"), c.get("should_cancel"), c.get("should_stop"), "architecture"):
            return stop
        project = db.query(Project).filter(Project.id == pid).first()
        _set_workflow(db, pid, current_stage="architecture", status="running")
        _emit(pid, "stage_started", {"stage": "architecture", "message": "Stage 2: Architecture design (with agent debate)"})
        architect = ArchitectureAgent(pid, db)
        res = architect.execute(project)
        if not res.get("success"):
            return _mark_failed(db, pid, res.get("summary", "architecture failed"))
        arch = db.query(ArchitectureDecision).filter(ArchitectureDecision.project_id == pid).first()
        comp = _merge_unique(state.get("completed_stages"), "architecture")
        return {
            "current_stage": "architecture",
            "completed_stages": comp,
            "architecture_style": arch.style if arch else "",
        }

    def architecture_approval_node(state: FactoryGraphState, config: RunnableConfig) -> dict:
        c = _ctx(config)
        db = c["db"]
        pid = state["project_id"]
        _set_workflow(db, pid, status="running", current_stage="architecture_approval")
        arch = db.query(ArchitectureDecision).filter(ArchitectureDecision.project_id == pid).first()
        if arch:
            arch.status = "approved"
            db.commit()
        _emit(pid, "approval_resolved", {
            "gate": "architecture",
            "decision": "approved",
            "message": f"Architecture auto-approved: {arch.style if arch else ''}. Review it in the UI.",
        })
        if state.get("stop_after_stage") == "architecture":
            return _mark_stopped(db, pid, "architecture")
        return {"current_stage": "architecture_approval"}

    def planning_node(state: FactoryGraphState, config: RunnableConfig) -> dict:
        c = _ctx(config)
        db = c["db"]
        pid = state["project_id"]
        if stop := _check_controls(db, pid, c.get("wait_if_paused"), c.get("should_cancel"), c.get("should_stop"), "planning"):
            return stop
        project = db.query(Project).filter(Project.id == pid).first()
        _set_workflow(db, pid, current_stage="planning", status="running")
        _emit(pid, "stage_started", {"stage": "planning", "message": "Stage 3: Task planning"})
        planner = PlanningAgent(pid, db)
        res = planner.execute(project)
        if not res.get("success"):
            return _mark_failed(db, pid, res.get("summary", "planning failed"))
        tcount = db.query(AgentTask).filter(AgentTask.project_id == pid).count()
        comp = _merge_unique(state.get("completed_stages"), "planning")
        if state.get("stop_after_stage") == "planning":
            return {"task_count": tcount, **_mark_stopped(db, pid, "planning", comp)}
        return {
            "current_stage": "planning",
            "completed_stages": comp,
            "task_count": tcount,
        }

    def coding_node(state: FactoryGraphState, config: RunnableConfig) -> dict:
        c = _ctx(config)
        db = c["db"]
        pid = state["project_id"]
        wait_fn = c.get("wait_if_paused")
        cancel_fn = c.get("should_cancel")
        stop_fn = c.get("should_stop")
        project = db.query(Project).filter(Project.id == pid).first()

        _set_workflow(db, pid, current_stage="coding", status="running")
        _emit(pid, "stage_started", {"stage": "coding", "message": "Stage 4: Code generation"})
        coder = CodingAgent(pid, db)
        tasks = (
            db.query(AgentTask)
            .filter(AgentTask.project_id == pid)
            .order_by(AgentTask.created_at.asc())
            .all()
        )
        # Support standalone coding execution if user skipped planning
        if not tasks:
            wf_row = db.query(Workflow).filter(Workflow.project_id == pid).first()
            fallback_task = AgentTask(
                project_id=pid,
                workflow_id=wf_row.id if wf_row else None,
                agent_name="coder",
                task_type="modify_source" if getattr(project, "project_mode", "new") == "import" else "create_source",
                title="Implement project changes",
                description=project.description if project else "Implement requested features",
                assigned_to="coder",
                status="pending",
            )
            db.add(fallback_task)
            db.commit()
            db.refresh(fallback_task)
            tasks = [fallback_task]

        written_all: list[str] = list(state.get("files_written") or [])
        failed_msgs: list[str] = []

        for i, task in enumerate(tasks):
            if stop := _check_controls(db, pid, wait_fn, cancel_fn, stop_fn, "coding"):
                return stop
            # Preserve previously completed coding tasks (avoid repeating completed work)
            if task.status == "completed":
                _emit(pid, "task_skipped", {"task": task.title, "reason": "Already completed"})
                continue

            task.status = "running"
            db.commit()
            _emit(pid, "task_started", {"task": task.title, "index": i, "total": len(tasks)})
            try:
                code_result = coder.execute(project, task)
                task.status = "completed" if code_result.get("success") else "failed"
                task.result_summary = code_result.get("summary", "")
                for fp in code_result.get("files_written", []):
                    if fp not in written_all:
                        written_all.append(fp)
            except Exception as exc:
                logger.error(f"Coding task failed: {exc}", exc_info=True)
                task.status = "failed"
                task.result_summary = str(exc)[:300]
                failed_msgs.append(f"{task.title}: {str(exc)[:200]}")
            db.commit()
            _emit(pid, "task_completed", {"task": task.title, "status": task.status})

        # Validate Python syntax of workspace files to catch broken edits early -> route to replanning
        syntax_errors = []
        for gf in db.query(GeneratedFile).filter(GeneratedFile.project_id == pid).all():
            if gf.path.lower().endswith(".py") and (gf.content or "").strip():
                try:
                    ast.parse(gf.content)
                except SyntaxError as exc:
                    syntax_errors.append(f"{gf.path}:{exc.lineno}: {exc.msg}")

        needs_replan = bool(failed_msgs or syntax_errors)
        failure_reason = "; ".join(failed_msgs + syntax_errors)[:600]
        comp = _merge_unique(state.get("completed_stages"), "coding")

        if state.get("stop_after_stage") == "coding" and not needs_replan:
            return {
                "files_written": written_all,
                "needs_replan": False,
                **_mark_stopped(db, pid, "coding", comp),
            }
        return {
            "current_stage": "coding",
            "completed_stages": comp,
            "files_written": written_all,
            "needs_replan": needs_replan,
            "failed_stage": "coding" if needs_replan else "",
            "failure_reason": failure_reason,
        }

    def testing_node(state: FactoryGraphState, config: RunnableConfig) -> dict:
        c = _ctx(config)
        db = c["db"]
        pid = state["project_id"]
        if stop := _check_controls(db, pid, c.get("wait_if_paused"), c.get("should_cancel"), c.get("should_stop"), "testing"):
            return stop
        project = db.query(Project).filter(Project.id == pid).first()
        _set_workflow(db, pid, current_stage="testing", status="running")
        _emit(pid, "stage_started", {"stage": "testing", "message": "Stage 5: Test generation & execution"})
        qa = QA_Agent(pid, db)
        res = qa.execute(project)
        open_bugs = (
            db.query(BugReport)
            .filter(BugReport.project_id == pid, BugReport.status.in_(["open", "fixing"]))
            .count()
        )
        comp = _merge_unique(state.get("completed_stages"), "testing")
        failed_cnt = int(res.get("failed", 0))
        out = {
            "current_stage": "testing",
            "completed_stages": comp,
            "tests_passed": int(res.get("passed", 0)),
            "tests_failed": failed_cnt,
            "open_bugs": open_bugs,
            "needs_replan": False,
            "failed_stage": "testing" if (open_bugs > 0 or failed_cnt > 0) else "",
            "failure_reason": res.get("summary", "") if (open_bugs > 0 or failed_cnt > 0) else "",
        }
        if state.get("stop_after_stage") == "testing":
            return {**out, **_mark_stopped(db, pid, "testing", comp)}
        return out

    def debugging_node(state: FactoryGraphState, config: RunnableConfig) -> dict:
        c = _ctx(config)
        db = c["db"]
        pid = state["project_id"]
        wait_fn = c.get("wait_if_paused")
        cancel_fn = c.get("should_cancel")
        stop_fn = c.get("should_stop")
        if stop := _check_controls(db, pid, wait_fn, cancel_fn, stop_fn, "debugging"):
            return stop

        project = db.query(Project).filter(Project.id == pid).first()
        attempt = (state.get("debug_attempts") or 0) + 1
        max_retries = state.get("max_debug_retries") or settings.MAX_DEBUG_RETRIES

        _set_workflow(db, pid, current_stage="debugging", status="running")
        _emit(pid, "stage_started", {
            "stage": "debugging",
            "message": f"Stage 6: Bug fixing pass {attempt}/{max_retries}",
        })
        debugger = DebuggingAgent(pid, db)
        bugs = (
            db.query(BugReport)
            .filter(BugReport.project_id == pid, BugReport.status.in_(["open", "fixing"]))
            .all()
        )
        for bug in bugs:
            if stop := _check_controls(db, pid, wait_fn, cancel_fn, stop_fn, "debugging"):
                return stop
            try:
                fix_result = debugger.execute(project, bug)
            except Exception as exc:
                logger.warning(f"Debugging pass failed for {bug.test_name}: {exc}")
                bug.fix_attempts = (bug.fix_attempts or 0) + 1
                fix_result = {"resolved": False, "summary": str(exc)[:200]}
                db.commit()
            if fix_result.get("resolved"):
                _emit(pid, "bug_fixed", {"test": bug.test_name, "message": fix_result["summary"]})
            elif attempt >= max_retries or bug.status == "unresolved":
                bug.status = "unresolved"
                db.commit()
                _emit(pid, "bug_unresolved", {"test": bug.test_name, "message": "Retry limit reached"})

        remaining_open = (
            db.query(BugReport)
            .filter(BugReport.project_id == pid, BugReport.status.in_(["open", "fixing"]))
            .count()
        )
        unresolved_cnt = (
            db.query(BugReport)
            .filter(BugReport.project_id == pid, BugReport.status == "unresolved")
            .count()
        )
        comp = _merge_unique(state.get("completed_stages"), "debugging")
        trigger_replan = (attempt >= max_retries and (remaining_open > 0 or unresolved_cnt > 0))
        out = {
            "current_stage": "debugging",
            "completed_stages": comp,
            "debug_attempts": attempt,
            "open_bugs": remaining_open,
            "needs_replan": trigger_replan,
            "failed_stage": "debugging" if trigger_replan else "",
            "failure_reason": f"{remaining_open + unresolved_cnt} unresolved bug(s) after {attempt} debug attempts" if trigger_replan else "",
        }
        if state.get("stop_after_stage") == "debugging" and not trigger_replan:
            return {**out, **_mark_stopped(db, pid, "debugging", comp)}
        return out

    def replanning_node(state: FactoryGraphState, config: RunnableConfig) -> dict:
        c = _ctx(config)
        db = c["db"]
        pid = state["project_id"]
        if stop := _check_controls(db, pid, c.get("wait_if_paused"), c.get("should_cancel"), c.get("should_stop"), "replanning"):
            return stop
        project = db.query(Project).filter(Project.id == pid).first()
        attempt = (state.get("replan_attempts") or 0) + 1
        failed_stage = state.get("failed_stage") or state.get("current_stage") or "coding"
        reason = state.get("failure_reason") or "Stage failure recovery"

        _set_workflow(db, pid, current_stage="replanning", status="running")
        _emit(pid, "replan_triggered", {
            "attempt": attempt,
            "failed_stage": failed_stage,
            "reason": reason[:200],
        })
        planner = PlanningAgent(pid, db)
        planner.replan(project, failed_stage, reason)

        # Allow coding and testing to re-run with newly replanned recovery tasks
        comp = _merge_unique(
            [s for s in (state.get("completed_stages") or []) if s not in ("coding", "testing", "debugging")],
            "replanning",
        )
        stage_order = list(state.get("stage_order") or [])
        for req_s in ("coding", "testing"):
            if req_s not in stage_order and req_s not in (state.get("skip_stages") or []):
                stage_order.append(req_s)

        return {
            "current_stage": "replanning",
            "replan_attempts": attempt,
            "needs_replan": False,
            "failed_stage": "",
            "failure_reason": "",
            "completed_stages": comp,
            "stage_order": stage_order,
        }

    def security_node(state: FactoryGraphState, config: RunnableConfig) -> dict:
        c = _ctx(config)
        db = c["db"]
        pid = state["project_id"]
        if stop := _check_controls(db, pid, c.get("wait_if_paused"), c.get("should_cancel"), c.get("should_stop"), "security"):
            return stop
        project = db.query(Project).filter(Project.id == pid).first()
        _set_workflow(db, pid, current_stage="security", status="running")
        _emit(pid, "stage_started", {"stage": "security", "message": "Stage 7: Security review"})
        sec = SecurityAgent(pid, db)
        sec_result = sec.execute(project)
        comp = _merge_unique(state.get("completed_stages"), "security")
        findings_cnt = len(sec_result.get("findings", []))
        if state.get("stop_after_stage") == "security":
            return {"security_findings": findings_cnt, **_mark_stopped(db, pid, "security", comp)}
        return {
            "current_stage": "security",
            "completed_stages": comp,
            "security_findings": findings_cnt,
        }

    def documentation_node(state: FactoryGraphState, config: RunnableConfig) -> dict:
        c = _ctx(config)
        db = c["db"]
        pid = state["project_id"]
        if stop := _check_controls(db, pid, c.get("wait_if_paused"), c.get("should_cancel"), c.get("should_stop"), "documentation"):
            return stop
        project = db.query(Project).filter(Project.id == pid).first()
        _set_workflow(db, pid, current_stage="documentation", status="running")
        _emit(pid, "stage_started", {"stage": "documentation", "message": "Stage 8: Documentation generation"})
        docs = DocumentationAgent(pid, db)
        docs.execute(project)
        docs_count = db.query(Documentation).filter(Documentation.project_id == pid).count()
        comp = _merge_unique(state.get("completed_stages"), "documentation")
        if state.get("stop_after_stage") == "documentation":
            return {"docs_count": docs_count, **_mark_stopped(db, pid, "documentation", comp)}
        return {
            "current_stage": "documentation",
            "completed_stages": comp,
            "docs_count": docs_count,
        }

    def scoring_node(state: FactoryGraphState, config: RunnableConfig) -> dict:
        c = _ctx(config)
        db = c["db"]
        pid = state["project_id"]
        project = db.query(Project).filter(Project.id == pid).first()

        _set_workflow(db, pid, current_stage="scoring", status="running")
        _emit(pid, "stage_started", {"stage": "scoring", "message": "Calculating quality score from real metrics"})

        decisions = state.get("stage_decisions") or {}

        tests = db.query(TestCase).filter(TestCase.project_id == pid).all()
        passed = sum(1 for t in tests if t.status == "passed")
        total = len(tests)
        if total:
            test_rate = passed / total
        elif decisions.get("testing", {}).get("decision") == "skip_verified":
            test_rate = 1.0
        else:
            test_rate = 0.0

        bugs_all = db.query(BugReport).filter(BugReport.project_id == pid).all()
        fixed_bugs = sum(1 for b in bugs_all if b.status == "fixed")
        bug_fix_rate = (fixed_bugs / len(bugs_all)) if bugs_all else 1.0

        reqs_all = db.query(Requirement).filter(Requirement.project_id == pid).all()
        approved_reqs = sum(1 for r in reqs_all if r.approved == "approved")
        if reqs_all:
            req_coverage = approved_reqs / len(reqs_all)
        elif decisions.get("requirements", {}).get("decision") in ("skip_verified", "skip_user", "preserve_checkpoint"):
            req_coverage = 1.0
        else:
            req_coverage = 0.0

        build_tasks = db.query(AgentTask).filter(AgentTask.project_id == pid).all()
        if build_tasks:
            build_success = 1.0 if all(t.status in ("completed", "skipped") for t in build_tasks) else 0.0
        elif decisions.get("coding", {}).get("decision") in ("skip_verified", "preserve_checkpoint"):
            build_success = 1.0
        else:
            build_success = 0.0

        docs_count = db.query(Documentation).filter(Documentation.project_id == pid).count()
        if docs_count:
            doc_completeness = min(docs_count / 5.0, 1.0)
        elif decisions.get("documentation", {}).get("decision") == "skip_verified":
            doc_completeness = 1.0
        else:
            doc_completeness = 0.0

        sec_findings = int(state.get("security_findings") or 0)
        security_score = max(0.0, 1.0 - (sec_findings * 0.15))

        quality = round(
            (
                test_rate * 0.35
                + bug_fix_rate * 0.15
                + req_coverage * 0.15
                + build_success * 0.15
                + doc_completeness * 0.10
                + security_score * 0.10
            ) * 100,
            1,
        )

        breakdown = {
            "test_pass_rate": {"value": round(test_rate * 100, 1), "weight": "35%"},
            "bug_fix_rate": {"value": round(bug_fix_rate * 100, 1), "weight": "15%"},
            "requirements_coverage": {"value": round(req_coverage * 100, 1), "weight": "15%"},
            "build_success": {"value": round(build_success * 100, 1), "weight": "15%"},
            "documentation_completeness": {"value": round(doc_completeness * 100, 1), "weight": "10%"},
            "security": {"value": round(security_score * 100, 1), "weight": "10%"},
        }

        comp = _merge_unique(state.get("completed_stages"), "scoring")
        if project:
            project.quality_score = quality
            project.quality_breakdown = breakdown
            project.status = "completed"
            project.completed_at = datetime.utcnow()
            db.commit()

        _set_workflow(db, pid, status="completed", current_stage="done", completed_at=datetime.utcnow())
        _emit(pid, "workflow_completed", {
            "message": "Software factory pipeline complete",
            "quality_score": quality,
            "quality_breakdown": breakdown,
            "passed": passed,
            "total_tests": total,
            "skipped_stages": state.get("skipped_stages") or [],
            "terminal": True,
        })
        return {
            "current_stage": "done",
            "completed_stages": comp,
            "quality_score": quality,
            "quality_breakdown": breakdown,
            "status": "completed",
        }

    # ── Pure conditional routing helpers ──────────────────────────────────────
    _DISPATCH_TARGETS = {
        "requirements": "requirements",
        "architecture": "architecture",
        "planning": "planning",
        "coding": "coding",
        "testing": "testing",
        "debugging": "debugging",
        "replanning": "replanning",
        "security": "security",
        "documentation": "documentation",
        "scoring": "scoring",
        END: END,
    }

    def _next_planned_stage(state: FactoryGraphState, after_stage: str) -> str:
        if state.get("status") in ("failed", "cancelled", "stopped"):
            return END
        order = state.get("stage_order") or []
        done = set(state.get("completed_stages") or [])
        start_idx = CANONICAL_STAGES.index(after_stage) + 1 if after_stage in CANONICAL_STAGES else 0
        for nxt in CANONICAL_STAGES[start_idx:]:
            if nxt in ("debugging",):
                continue
            if nxt == "scoring":
                return "scoring"
            if nxt in order and nxt not in done:
                return nxt
        return "scoring"

    def _route_entry(state: FactoryGraphState) -> str:
        mode = state.get("project_mode") or "new"
        exec_mode = state.get("execution_mode") or "auto"
        selected = state.get("selected_stages") or []
        skip_list = state.get("skip_stages") or []
        done = state.get("completed_stages") or []
        if (
            mode == "import"
            and not state.get("analysis_complete")
            and "repo_analysis" not in done
            and "repo_analysis" not in skip_list
            and (exec_mode != "selected" or not selected or "repo_analysis" in selected)
        ):
            return "repo_analysis"
        return "assess_stages"

    def _route_after(after_stage: str):
        def _router(state: FactoryGraphState) -> str:
            return _next_planned_stage(state, after_stage)
        return _router

    def _route_or_end(next_node: str):
        def _router(state: FactoryGraphState) -> str:
            if state.get("status") in ("failed", "cancelled", "stopped"):
                return END
            return next_node
        return _router

    def _route_after_coding(state: FactoryGraphState) -> str:
        if state.get("status") in ("failed", "cancelled", "stopped"):
            return END
        max_rp = state.get("max_replans") if state.get("max_replans") is not None else MAX_REPLANS
        if (
            state.get("needs_replan")
            and (state.get("replan_attempts") or 0) < max_rp
            and "planning" not in (state.get("skip_stages") or [])
        ):
            return "replanning"
        return _next_planned_stage(state, "coding")

    def _route_after_testing(state: FactoryGraphState) -> str:
        if state.get("status") in ("failed", "cancelled", "stopped"):
            return END
        skip_list = state.get("skip_stages") or []
        exec_mode = state.get("execution_mode") or "auto"
        selected = state.get("selected_stages") or []
        debug_allowed = "debugging" not in skip_list and (exec_mode != "selected" or not selected or "debugging" in selected)
        max_dbg = state.get("max_debug_retries") if state.get("max_debug_retries") is not None else settings.MAX_DEBUG_RETRIES

        if (state.get("open_bugs") or 0) > 0 or (state.get("tests_failed") or 0) > 0:
            if debug_allowed and max_dbg > 0:
                return "debugging"
            max_rp = state.get("max_replans") if state.get("max_replans") is not None else MAX_REPLANS
            if (state.get("replan_attempts") or 0) < max_rp and "coding" not in skip_list:
                return "replanning"
        return _next_planned_stage(state, "testing")

    def _route_after_debugging(state: FactoryGraphState) -> str:
        if state.get("status") in ("failed", "cancelled", "stopped"):
            return END
        max_r = state.get("max_debug_retries") if state.get("max_debug_retries") is not None else settings.MAX_DEBUG_RETRIES
        if (state.get("open_bugs") or 0) > 0 and (state.get("debug_attempts") or 0) < max_r:
            return "debugging"
        max_rp = state.get("max_replans") if state.get("max_replans") is not None else MAX_REPLANS
        if (
            state.get("needs_replan")
            and (state.get("replan_attempts") or 0) < max_rp
            and "coding" not in (state.get("skip_stages") or [])
        ):
            return "replanning"
        return _next_planned_stage(state, "debugging")

    graph = StateGraph(FactoryGraphState)
    graph.add_node("repo_analysis", repo_analysis_node)
    graph.add_node("assess_stages", assess_stages_node)
    graph.add_node("requirements", requirements_node)
    graph.add_node("requirements_approval", requirements_approval_node)
    graph.add_node("architecture", architecture_node)
    graph.add_node("architecture_approval", architecture_approval_node)
    graph.add_node("planning", planning_node)
    graph.add_node("coding", coding_node)
    graph.add_node("testing", testing_node)
    graph.add_node("debugging", debugging_node)
    graph.add_node("replanning", replanning_node)
    graph.add_node("security", security_node)
    graph.add_node("documentation", documentation_node)
    graph.add_node("scoring", scoring_node)

    graph.add_conditional_edges(START, _route_entry, {"repo_analysis": "repo_analysis", "assess_stages": "assess_stages"})
    graph.add_conditional_edges("repo_analysis", _route_or_end("assess_stages"), {"assess_stages": "assess_stages", END: END})
    graph.add_conditional_edges("assess_stages", _route_after("repo_analysis"), _DISPATCH_TARGETS)

    graph.add_conditional_edges("requirements", _route_or_end("requirements_approval"), {"requirements_approval": "requirements_approval", END: END})
    graph.add_conditional_edges("requirements_approval", _route_after("requirements"), _DISPATCH_TARGETS)
    graph.add_conditional_edges("architecture", _route_or_end("architecture_approval"), {"architecture_approval": "architecture_approval", END: END})
    graph.add_conditional_edges("architecture_approval", _route_after("architecture"), _DISPATCH_TARGETS)

    graph.add_conditional_edges("planning", _route_after("planning"), _DISPATCH_TARGETS)
    graph.add_conditional_edges("coding", _route_after_coding, _DISPATCH_TARGETS)
    graph.add_conditional_edges("testing", _route_after_testing, _DISPATCH_TARGETS)
    graph.add_conditional_edges("debugging", _route_after_debugging, _DISPATCH_TARGETS)
    graph.add_conditional_edges("replanning", _route_or_end("coding"), {"coding": "coding", END: END})
    graph.add_conditional_edges("security", _route_after("security"), _DISPATCH_TARGETS)
    graph.add_conditional_edges("documentation", _route_after("documentation"), _DISPATCH_TARGETS)
    graph.add_edge("scoring", END)

    cp = checkpointer if checkpointer is not None else get_factory_checkpointer()
    return graph.compile(checkpointer=cp)
