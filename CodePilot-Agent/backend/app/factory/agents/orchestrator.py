"""
Orchestrator — runs the complete SDLC pipeline in a background thread.

Stages:
  requirements → [USER APPROVAL GATE] → architecture → [USER APPROVAL GATE]
  → planning → coding (per task) → testing → debugging (bounded loop)
  → security → documentation → quality score → complete
"""
import json
import logging
import threading
import uuid
from datetime import datetime

from app.factory.db import SessionLocal
from app.factory.models import (
    Project, Workflow, AgentTask, Requirement, ArchitectureDecision,
    TestCase, BugReport, Approval, ProjectMemory,
)
from app.factory.services.event_bus import event_bus
from app.factory.services.approval_service import approval_service
from app.factory.security import project_root
from app.factory.config import settings

logger = logging.getLogger("forgeflow.orchestrator")

# In-memory control flags
_controls: dict[str, dict] = {}   # project_id → {"cancel": bool, "pause": bool}


def cancel_workflow(project_id: str):
    _controls.setdefault(project_id, {})["cancel"] = True


def pause_workflow(project_id: str):
    _controls.setdefault(project_id, {})["pause"] = True


def resume_workflow(project_id: str):
    ctl = _controls.get(project_id, {})
    ctl["pause"] = False


def _should_cancel(project_id: str) -> bool:
    return _controls.get(project_id, {}).get("cancel", False)


def _is_paused(project_id: str) -> bool:
    return _controls.get(project_id, {}).get("pause", False)


def _wait_if_paused(project_id: str):
    """Block while paused (checks every second)."""
    while _is_paused(project_id) and not _should_cancel(project_id):
        time_sleep(1)


def time_sleep(s):
    import time
    time.sleep(s)


def start_workflow(project_id: str):
    """Launch the pipeline in a daemon thread."""
    t = threading.Thread(target=_run, args=(project_id,), daemon=True)
    t.start()
    return t


def _emit(project_id: str, event_type: str, data: dict):
    event_bus.publish(project_id, event_type, data)


def _request_approval(db, project_id: str, gate: str, requested_by: str,
                      summary: str, payload: dict) -> str:
    """Create an Approval row, emit SSE, and block until the user decides.
    Returns 'approved' | 'rejected' | 'timeout'."""
    approval_id = str(uuid.uuid4())
    row = Approval(
        id=approval_id,
        project_id=project_id,
        gate=gate,
        requested_by=requested_by,
        summary=summary,
        payload=json.dumps(payload, default=str)[:4000],
        status="pending",
    )
    db.add(row)
    db.commit()

    approval_service.register(approval_id)
    _emit(project_id, "approval_requested", {
        "approval_id": approval_id,
        "gate": gate,
        "summary": summary,
        "requested_by": requested_by,
        "payload": payload,
    })

    decision = approval_service.wait(approval_id, timeout=600.0)
    if decision == "timeout":
        row = db.query(Approval).filter(Approval.id == approval_id).first()
        if row:
            row.status = "timeout"
            db.commit()
    _emit(project_id, "approval_resolved", {
        "approval_id": approval_id, "gate": gate, "decision": decision,
    })
    return decision


def _set_workflow(db, project_id: str, **fields):
    wf = db.query(Workflow).filter(Workflow.project_id == project_id).first()
    if wf:
        for k, v in fields.items():
            setattr(wf, k, v)
        db.commit()


def _run(project_id: str):
    """The full pipeline. Each stage runs, then hands its output to the next."""
    from app.factory.agents.product_analyst import ProductAnalystAgent
    from app.factory.agents.architect import ArchitectureAgent
    from app.factory.agents.planner import PlanningAgent
    from app.factory.agents.coder import CodingAgent
    from app.factory.agents.qa import QA_Agent
    from app.factory.agents.debugger import DebuggingAgent
    from app.factory.agents.security import SecurityAgent
    from app.factory.agents.docs import DocumentationAgent

    db = SessionLocal()
    _controls[project_id] = {"cancel": False, "pause": False}

    try:
        project = db.query(Project).filter(Project.id == project_id).first()
        if not project:
            return

        project.status = "running"
        db.commit()
        _set_workflow(db, project_id, status="running", started_at=datetime.utcnow())
        _emit(project_id, "workflow_started", {"message": "Software factory pipeline started"})

        # ── STAGE 1: Requirements ─────────────────────────────────────────────
        _wait_if_paused(project_id)
        if _should_cancel(project_id):
            return _cancelled(db, project_id)

        _set_workflow(db, project_id, current_stage="requirements")
        _emit(project_id, "stage_started", {"stage": "requirements", "message": "Stage 1: Requirements analysis"})
        analyst = ProductAnalystAgent(project_id, db)
        req_result = analyst.execute(project)
        if not req_result["success"]:
            return _failed(db, project_id, req_result.get("summary", "requirements failed"))

        # ── APPROVAL GATE 1: Requirements (auto-approve for unattended mode) ───────────────────────────
        _set_workflow(db, project_id, status="running", current_stage="requirements_approval")
        reqs = db.query(Requirement).filter(Requirement.project_id == project_id).all()
        # Auto-approve: record the decision but don't block execution.
        # In attended mode, replace this with _request_approval(...)
        for r in reqs:
            r.approved = "approved"
        db.commit()
        _emit(project_id, "approval_resolved", {
            "gate": "requirements",
            "decision": "approved",
            "message": f"Requirements auto-approved ({len(reqs)} items). Review them in the UI.",
        })

        # ── STAGE 2: Architecture ────────────────────────────────────────────
        _wait_if_paused(project_id)
        if _should_cancel(project_id):
            return _cancelled(db, project_id)

        _set_workflow(db, project_id, current_stage="architecture", status="running")
        _emit(project_id, "stage_started", {"stage": "architecture", "message": "Stage 2: Architecture design (with agent debate)"})
        architect = ArchitectureAgent(project_id, db)
        arch_result = architect.execute(project)
        if not arch_result["success"]:
            return _failed(db, project_id, arch_result.get("summary", "architecture failed"))

        # ── APPROVAL GATE 2: Architecture ────────────────────────────────────
        # ── APPROVAL GATE 2: Architecture (auto-approve for unattended mode) ──
        _set_workflow(db, project_id, status="running", current_stage="architecture_approval")
        arch = db.query(ArchitectureDecision).filter(ArchitectureDecision.project_id == project_id).first()
        # Auto-approve: record but don't block
        if arch:
            arch.status = "approved"
            db.commit()
        _emit(project_id, "approval_resolved", {
            "gate": "architecture",
            "decision": "approved",
            "message": f"Architecture auto-approved: {arch.style if arch else ''}. Review it in the UI.",
        })

        # ── STAGE 3: Planning ────────────────────────────────────────────────
        _wait_if_paused(project_id)
        if _should_cancel(project_id):
            return _cancelled(db, project_id)

        _set_workflow(db, project_id, current_stage="planning", status="running")
        _emit(project_id, "stage_started", {"stage": "planning", "message": "Stage 3: Task planning"})
        planner = PlanningAgent(project_id, db)
        plan_result = planner.execute(project)
        if not plan_result["success"]:
            return _failed(db, project_id, plan_result.get("summary", "planning failed"))

        # ── STAGE 4: Coding (execute each task) ──────────────────────────────
        _set_workflow(db, project_id, current_stage="coding", status="running")
        _emit(project_id, "stage_started", {"stage": "coding", "message": "Stage 4: Code generation"})
        coder = CodingAgent(project_id, db)
        tasks = (
            db.query(AgentTask)
            .filter(AgentTask.project_id == project_id)
            .order_by(AgentTask.created_at.asc())
            .all()
        )
        for i, task in enumerate(tasks):
            _wait_if_paused(project_id)
            if _should_cancel(project_id):
                return _cancelled(db, project_id)

            # Simple dependency satisfaction: run in listed order
            task.status = "running"
            db.commit()
            _emit(project_id, "task_started", {"task": task.title, "index": i, "total": len(tasks)})

            try:
                code_result = coder.execute(project, task)
                task.status = "completed" if code_result["success"] else "failed"
                task.result_summary = code_result.get("summary", "")
            except Exception as exc:
                logger.error(f"Coding task failed: {exc}", exc_info=True)
                task.status = "failed"
                task.result_summary = str(exc)[:300]
            db.commit()
            _emit(project_id, "task_completed", {"task": task.title, "status": task.status})

        # ── STAGE 5: Testing ─────────────────────────────────────────────────
        _wait_if_paused(project_id)
        if _should_cancel(project_id):
            return _cancelled(db, project_id)

        _set_workflow(db, project_id, current_stage="testing", status="running")
        _emit(project_id, "stage_started", {"stage": "testing", "message": "Stage 5: Test generation & execution"})
        qa = QA_Agent(project_id, db)
        test_result = qa.execute(project)

        # ── STAGE 6: Debugging loop (bounded) ───────────────────────────────
        _set_workflow(db, project_id, current_stage="debugging", status="running")
        _emit(project_id, "stage_started", {"stage": "debugging", "message": "Stage 6: Bug fixing loop"})
        debugger = DebuggingAgent(project_id, db)

        open_bugs = (
            db.query(BugReport)
            .filter(BugReport.project_id == project_id, BugReport.status == "open")
            .all()
        )
        for bug in open_bugs:
            retries_left = settings.MAX_DEBUG_RETRIES
            while retries_left > 0 and bug.status in ("open", "fixing"):
                _wait_if_paused(project_id)
                if _should_cancel(project_id):
                    return _cancelled(db, project_id)

                fix_result = debugger.execute(project, bug)
                if fix_result.get("resolved"):
                    _emit(project_id, "bug_fixed", {"test": bug.test_name, "message": fix_result["summary"]})
                    break
                retries_left -= 1
                if retries_left <= 0 or bug.status == "unresolved":
                    _emit(project_id, "bug_unresolved", {"test": bug.test_name, "message": "Retry limit reached"})
                    break

        # ── STAGE 7: Security review ────────────────────────────────────────
        _wait_if_paused(project_id)
        if _should_cancel(project_id):
            return _cancelled(db, project_id)

        _set_workflow(db, project_id, current_stage="security", status="running")
        _emit(project_id, "stage_started", {"stage": "security", "message": "Stage 7: Security review"})
        security = SecurityAgent(project_id, db)
        sec_result = security.execute(project)

        # ── STAGE 8: Documentation ──────────────────────────────────────────
        _wait_if_paused(project_id)
        if _should_cancel(project_id):
            return _cancelled(db, project_id)

        _set_workflow(db, project_id, current_stage="documentation", status="running")
        _emit(project_id, "stage_started", {"stage": "documentation", "message": "Stage 8: Documentation generation"})
        docs = DocumentationAgent(project_id, db)
        docs_result = docs.execute(project)

        # ── Quality score (real metrics only) ────────────────────────────────
        _set_workflow(db, project_id, current_stage="scoring", status="running")
        _emit(project_id, "stage_started", {"stage": "scoring", "message": "Calculating quality score from real metrics"})

        from app.factory.models import Documentation as DocModel
        tests = db.query(TestCase).filter(TestCase.project_id == project_id).all()
        passed = sum(1 for t in tests if t.status == "passed")
        total = len(tests)
        test_rate = (passed / total) if total else 0.0

        bugs_all = db.query(BugReport).filter(BugReport.project_id == project_id).all()
        fixed_bugs = sum(1 for b in bugs_all if b.status == "fixed")
        bug_fix_rate = (fixed_bugs / len(bugs_all)) if bugs_all else 1.0

        reqs_all = db.query(Requirement).filter(Requirement.project_id == project_id).all()
        approved_reqs = sum(1 for r in reqs_all if r.approved == "approved")
        req_coverage = (approved_reqs / len(reqs_all)) if reqs_all else 0.0

        build_tasks = db.query(AgentTask).filter(AgentTask.project_id == project_id).all()
        build_success = 1.0 if (build_tasks and all(t.status in ("completed", "skipped") for t in build_tasks)) else 0.0

        docs_count = db.query(DocModel).filter(DocModel.project_id == project_id).count()
        doc_completeness = min(docs_count / 5.0, 1.0) if docs_count else 0.0

        sec_findings = len(sec_result.get("findings", []))
        security_score = max(0.0, 1.0 - (sec_findings * 0.15))

        quality = round(
            (test_rate * 0.35 + bug_fix_rate * 0.15 + req_coverage * 0.15 +
             build_success * 0.15 + doc_completeness * 0.10 + security_score * 0.10) * 100, 1
        )

        project.quality_score = quality
        project.quality_breakdown = {
            "test_pass_rate": {"value": round(test_rate * 100, 1), "weight": "35%"},
            "bug_fix_rate": {"value": round(bug_fix_rate * 100, 1), "weight": "15%"},
            "requirements_coverage": {"value": round(req_coverage * 100, 1), "weight": "15%"},
            "build_success": {"value": round(build_success * 100, 1), "weight": "15%"},
            "documentation_completeness": {"value": round(doc_completeness * 100, 1), "weight": "10%"},
            "security": {"value": round(security_score * 100, 1), "weight": "10%"},
        }
        project.status = "completed"
        project.completed_at = datetime.utcnow()
        db.commit()

        _set_workflow(db, project_id, status="completed", current_stage="done", completed_at=datetime.utcnow())
        _emit(project_id, "workflow_completed", {
            "message": "Software factory pipeline complete",
            "quality_score": quality,
            "quality_breakdown": project.quality_breakdown,
            "passed": passed, "total_tests": total,
            "terminal": True,
        })

    except Exception as exc:
        logger.error(f"Workflow crashed: {exc}", exc_info=True)
        _failed(db, project_id, str(exc))
    finally:
        _controls.pop(project_id, None)
        db.close()


def _failed(db, project_id: str, error: str):
    project = db.query(Project).filter(Project.id == project_id).first()
    if project:
        project.status = "failed"
        db.commit()
    _set_workflow(db, project_id, status="failed", error=error)
    _emit(project_id, "workflow_failed", {"message": error, "terminal": True})


def _cancelled(db, project_id: str):
    project = db.query(Project).filter(Project.id == project_id).first()
    if project:
        project.status = "cancelled"
        db.commit()
    _set_workflow(db, project_id, status="cancelled")
    _emit(project_id, "workflow_cancelled", {"message": "Workflow cancelled by user", "terminal": True})
