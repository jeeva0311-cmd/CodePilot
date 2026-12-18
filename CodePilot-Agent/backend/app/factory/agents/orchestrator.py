"""
Orchestrator — runs the ForgeFlow SDLC pipeline via the compiled LangGraph StateGraph.

Stages (executed via app.factory.graph.build_forgeflow_graph):
  requirements → requirements_approval → architecture → architecture_approval
  → planning → coding → testing → [debugging loop] → security → documentation → scoring
"""
import json
import logging
import threading
import uuid
from datetime import datetime

from app.factory.config import settings
from app.factory.db import SessionLocal
from app.factory.graph import build_forgeflow_graph
from app.factory.models import Approval, Project, Workflow
from app.factory.services.approval_service import approval_service
from app.factory.services.event_bus import event_bus

logger = logging.getLogger("forgeflow.orchestrator")

# In-memory control flags
_controls: dict[str, dict] = {}   # project_id → {"cancel": bool, "pause": bool, "stop": bool}


def cancel_workflow(project_id: str):
    _controls.setdefault(project_id, {})["cancel"] = True


def stop_workflow(project_id: str):
    ctl = _controls.setdefault(project_id, {})
    ctl["stop"] = True
    ctl["pause"] = False


def pause_workflow(project_id: str):
    _controls.setdefault(project_id, {})["pause"] = True


def resume_workflow(project_id: str):
    ctl = _controls.get(project_id, {})
    ctl["pause"] = False


def _should_cancel(project_id: str) -> bool:
    return _controls.get(project_id, {}).get("cancel", False)


def _should_stop(project_id: str) -> bool:
    return _controls.get(project_id, {}).get("stop", False)


def _is_paused(project_id: str) -> bool:
    return _controls.get(project_id, {}).get("pause", False)


def _wait_if_paused(project_id: str):
    """Block while paused (checks every second)."""
    while _is_paused(project_id) and not _should_cancel(project_id) and not _should_stop(project_id):
        time_sleep(1)


def time_sleep(s):
    import time
    time.sleep(s)


def start_workflow(project_id: str, options: dict | None = None, resume: bool = False):
    """Launch (or resume from checkpoint) the LangGraph SDLC pipeline in a daemon thread."""
    t = threading.Thread(target=_run, args=(project_id, options or {}, resume), daemon=True)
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


def _run(project_id: str, options: dict | None = None, resume: bool = False):
    """Execute or resume the flexible ForgeFlow LangGraph StateGraph with SQLite checkpointing."""
    from app.factory.services.stage_verifier import normalize_stage_list

    db = SessionLocal()
    _controls[project_id] = {"cancel": False, "pause": False, "stop": False}
    opts = options or {}

    try:
        project = db.query(Project).filter(Project.id == project_id).first()
        if not project:
            return

        wf = db.query(Workflow).filter(Workflow.project_id == project_id).first()
        mode = getattr(project, "project_mode", None) or "new"

        exec_mode = (opts.get("execution_mode") or (wf.execution_mode if wf else "auto") or "auto").lower()
        if exec_mode not in ("auto", "sequential", "selected"):
            exec_mode = "auto"

        sel_raw = opts.get("selected_stages") if opts.get("selected_stages") is not None else (wf.selected_stages if wf else [])
        skip_raw = opts.get("skip_stages") if opts.get("skip_stages") is not None else (wf.skip_stages if wf else [])
        selected_stages = normalize_stage_list(sel_raw)
        skip_stages = normalize_stage_list(skip_raw)
        stop_after = opts.get("stop_after_stage", "" if resume else (wf.stop_after_stage if wf else "")) or ""
        force_rerun = bool(opts.get("force_rerun", False))

        graph = build_forgeflow_graph()
        config = {
            "configurable": {
                "thread_id": project_id,
                "db": db,
                "wait_if_paused": _wait_if_paused,
                "should_cancel": _should_cancel,
                "should_stop": _should_stop,
            },
            "recursion_limit": 50,
        }

        saved_values: dict = {}
        if resume:
            try:
                snap = graph.get_state(config)
                if snap and snap.values:
                    saved_values = dict(snap.values)
            except Exception as exc:
                logger.warning(f"Could not load checkpoint for resume on {project_id}: {exc}")

        prior_completed = [] if force_rerun else list(saved_values.get("completed_stages") or [])
        initial_state = {
            **saved_values,
            "project_id": project_id,
            "project_mode": mode,
            "execution_mode": exec_mode,
            "selected_stages": selected_stages,
            "skip_stages": skip_stages,
            "stop_after_stage": stop_after,
            "completed_stages": prior_completed,
            "debug_attempts": 0 if force_rerun else int(saved_values.get("debug_attempts") or 0),
            "max_debug_retries": int(opts.get("max_debug_retries") or settings.MAX_DEBUG_RETRIES),
            "replan_attempts": 0 if force_rerun else int(saved_values.get("replan_attempts") or 0),
            "max_replans": int(opts.get("max_replans", 1)),
            "needs_replan": False,
            "status": "running",
            "error": "",
        }
        if not initial_state.get("current_stage"):
            initial_state["current_stage"] = "repo_analysis" if mode == "import" else "requirements"

        project.status = "running"
        db.commit()
        _set_workflow(
            db,
            project_id,
            status="running",
            execution_mode=exec_mode,
            selected_stages=selected_stages,
            skip_stages=skip_stages,
            stop_after_stage=stop_after,
            checkpoint_thread_id=project_id,
            started_at=datetime.utcnow(),
        )
        _emit(project_id, "workflow_started", {
            "message": f"Software factory pipeline {'resumed from checkpoint' if resume else 'started'} ({exec_mode} mode)",
            "execution_mode": exec_mode,
            "resumed": resume,
        })

        graph.invoke(initial_state, config=config)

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
