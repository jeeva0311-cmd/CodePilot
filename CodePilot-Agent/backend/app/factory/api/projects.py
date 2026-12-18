"""Project endpoints — CRUD, workflow control, blueprint, export."""
import io
import os
import shutil
import zipfile
from datetime import datetime
from pathlib import Path
from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field
from typing import Optional

from app.factory.db import get_db
from app.factory.models import Project, Workflow, AgentExecution, GeneratedFile
from app.factory.models.user import User
from app.factory.bridge import get_current_user
from app.factory.security import project_root
from app.factory.config import settings
from app.factory.services.event_bus import event_bus

router = APIRouter()


class ProjectCreate(BaseModel):
    name: str
    description: str
    require_approval: bool = False


class FolderImportRequest(BaseModel):
    name: Optional[str] = ""
    description: Optional[str] = ""
    folder_path: str
    require_approval: bool = False
    analyze_now: bool = True


class ApplySourceRequest(BaseModel):
    confirm: bool = False
    paths: Optional[list[str]] = None
    include_deletions: bool = False


class ProjectUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None


class WorkflowStartRequest(BaseModel):
    execution_mode: str = "auto"   # "auto" | "sequential" | "selected"
    selected_stages: list[str] = Field(default_factory=list)
    skip_stages: list[str] = Field(default_factory=list)
    stop_after_stage: str = ""
    force_rerun: bool = False
    resume: bool = False
    max_debug_retries: Optional[int] = None
    max_replans: Optional[int] = None


class WorkflowResumeRequest(BaseModel):
    execution_mode: Optional[str] = None
    selected_stages: Optional[list[str]] = None
    skip_stages: Optional[list[str]] = None
    stop_after_stage: str = ""


def _completed_stages_for_workflow(wf: Optional[Workflow], project_id: str, db: Session) -> list[str]:
    from app.factory.services.stage_verifier import CANONICAL_STAGES
    done: set[str] = set()
    decisions = dict(getattr(wf, "stage_decisions", None) or {}) if wf else {}
    for st, info in decisions.items():
        if isinstance(info, dict) and info.get("status") == "completed":
            done.add(st)
    rows = db.query(AgentExecution.stage).filter(
        AgentExecution.project_id == project_id,
        AgentExecution.status == "completed",
    ).all()
    for (st,) in rows:
        if st:
            done.add(st)
    return [s for s in CANONICAL_STAGES if s in done]


def _project_dict(p: Project, db: Session) -> dict:
    wf = db.query(Workflow).filter(Workflow.project_id == p.id).first()
    files = db.query(GeneratedFile).filter(GeneratedFile.project_id == p.id).count()
    completed = _completed_stages_for_workflow(wf, p.id, db) if wf else []
    checkpoint_avail = bool(
        wf and (
            getattr(wf, "checkpoint_thread_id", "")
            or wf.status in ("stopped", "failed", "cancelled", "completed")
        )
    )
    return {
        "id": p.id,
        "user_id": p.user_id,
        "name": p.name,
        "description": p.description,
        "project_mode": getattr(p, "project_mode", "new") or "new",
        "source_type": getattr(p, "source_type", "") or "",
        "source_path": getattr(p, "source_path", "") or "",
        "require_approval": bool(getattr(p, "require_approval", False)),
        "status": p.status,
        "workflow_stage": wf.current_stage if wf else None,
        "workflow_status": wf.status if wf else None,
        "execution_mode": (getattr(wf, "execution_mode", None) or "auto") if wf else "auto",
        "selected_stages": list(getattr(wf, "selected_stages", None) or []) if wf else [],
        "skip_stages": list(getattr(wf, "skip_stages", None) or []) if wf else [],
        "skipped_stages": list(getattr(wf, "skipped_stages", None) or []) if wf else [],
        "stage_decisions": dict(getattr(wf, "stage_decisions", None) or {}) if wf else {},
        "stop_after_stage": (getattr(wf, "stop_after_stage", None) or "") if wf else "",
        "completed_stages": completed,
        "checkpoint_available": checkpoint_avail,
        "quality_score": p.quality_score,
        "quality_breakdown": p.quality_breakdown or {},
        "blueprint": p.blueprint or {},
        "repo_analysis": getattr(p, "repo_analysis", None) or {},
        "file_count": files,
        "created_at": p.created_at.isoformat() if p.created_at else None,
        "completed_at": p.completed_at.isoformat() if p.completed_at else None,
    }


@router.get("/projects")
def list_projects(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    projects = (
        db.query(Project)
        .filter(Project.user_id == user.id)
        .order_by(Project.created_at.desc())
        .all()
    )
    return [_project_dict(p, db) for p in projects]


@router.post("/projects", status_code=201)
def create_project(
    body: ProjectCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not body.name.strip():
        raise HTTPException(400, "Project name is required")
    if not body.description.strip():
        raise HTTPException(400, "Project description (your software idea) is required")

    project = Project(
        user_id=user.id,
        name=body.name.strip(),
        description=body.description.strip(),
        project_mode="new",
        require_approval=body.require_approval,
        status="created",
        workspace_path=str(project_root("pending")),  # fixed after ID exists
    )
    db.add(project)
    db.commit()
    db.refresh(project)

    # Assign isolated workspace now that we have the ID
    ws = project_root(project.id)
    project.workspace_path = str(ws)
    wf = Workflow(project_id=project.id, current_stage="requirements", status="idle")
    db.add(wf)
    db.commit()
    db.refresh(project)

    return _project_dict(project, db)


_DEFAULT_IMPORT_GOAL = (
    "Analyze the existing repository architecture, identify bugs, missing features, "
    "and technical debt, implement improvements while preserving working behavior, "
    "run and expand tests, and update documentation."
)


def _create_imported_project_shell(
    db: Session,
    user: User,
    name: str,
    description: str,
    source_type: str,
    source_path: str,
    require_approval: bool,
) -> Project:
    project = Project(
        user_id=user.id,
        name=name.strip(),
        description=(description or "").strip() or _DEFAULT_IMPORT_GOAL,
        project_mode="import",
        source_type=source_type,
        source_path=source_path,
        require_approval=bool(require_approval),
        status="created",
        workspace_path=str(project_root("pending")),
    )
    db.add(project)
    db.commit()
    db.refresh(project)

    ws = project_root(project.id)
    project.workspace_path = str(ws)
    wf = Workflow(project_id=project.id, current_stage="repo_analysis", status="idle")
    db.add(wf)
    db.commit()
    db.refresh(project)
    return project


def _cleanup_failed_import(db: Session, project: Project):
    try:
        ws = project_root(project.id)
        if ws.exists():
            shutil.rmtree(ws, ignore_errors=True)
        db.delete(project)
        db.commit()
    except Exception:
        db.rollback()


@router.post("/projects/import/folder", status_code=201)
def import_folder_project(
    body: FolderImportRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Import an existing local repository folder into an isolated Factory project."""
    from app.factory.security import validate_import_folder
    from app.factory.services.repo_importer import import_local_folder
    from app.factory.services.repo_analyzer import scan_repository

    try:
        valid_dir = validate_import_folder(body.folder_path)
    except ValueError as exc:
        raise HTTPException(400, str(exc))

    proj_name = (body.name or "").strip() or valid_dir.name or "Imported Project"
    project = _create_imported_project_shell(
        db, user, proj_name, body.description or "", "local_folder", str(valid_dir), body.require_approval,
    )
    try:
        import_res = import_local_folder(db, project, str(valid_dir))
        if body.analyze_now:
            scan = scan_repository(project_root(project.id), run_tests=True)
            project.repo_analysis = {"scan": scan, "summary": f"Imported {import_res['imported_count']} file(s) from {valid_dir.name}."}
            db.commit()
    except ValueError as exc:
        _cleanup_failed_import(db, project)
        raise HTTPException(400, str(exc))

    db.refresh(project)
    return {**_project_dict(project, db), "import_summary": import_res}


@router.post("/projects/import/zip", status_code=201)
async def import_zip_project(
    file: UploadFile = File(...),
    name: str = Form(""),
    description: str = Form(""),
    require_approval: bool = Form(False),
    analyze_now: bool = Form(True),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Import an existing repository from an uploaded ZIP archive."""
    from app.factory.services.repo_importer import import_zip_archive
    from app.factory.services.repo_analyzer import scan_repository

    fname = (file.filename or "upload.zip").strip()
    if not fname.lower().endswith(".zip"):
        raise HTTPException(400, "Please upload a .zip archive")

    raw_bytes = await file.read()
    proj_name = name.strip() or Path(fname).stem or "Imported ZIP Project"
    project = _create_imported_project_shell(
        db, user, proj_name, description, "zip_upload", fname, require_approval,
    )
    try:
        import_res = import_zip_archive(db, project, raw_bytes, filename=fname)
        if analyze_now:
            scan = scan_repository(project_root(project.id), run_tests=True)
            project.repo_analysis = {"scan": scan, "summary": f"Imported {import_res['imported_count']} file(s) from {fname}."}
            db.commit()
    except ValueError as exc:
        _cleanup_failed_import(db, project)
        raise HTTPException(400, str(exc))

    db.refresh(project)
    return {**_project_dict(project, db), "import_summary": import_res}


@router.get("/projects/{project_id}/analysis")
def get_project_analysis(
    project_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p = db.query(Project).filter(Project.id == project_id, Project.user_id == user.id).first()
    if not p:
        raise HTTPException(404, "Project not found")
    return p.repo_analysis or {}


@router.post("/projects/{project_id}/analyze")
def analyze_project_repo(
    project_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Run full repository scan + LLM gap/bug/technical-debt analysis on demand."""
    from app.factory.services.repo_analyzer import analyze_repository
    p = db.query(Project).filter(Project.id == project_id, Project.user_id == user.id).first()
    if not p:
        raise HTTPException(404, "Project not found")
    return analyze_repository(db, p, run_tests=True)


@router.get("/projects/{project_id}/changes")
def get_project_changes(
    project_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return baseline-vs-current proposed/applied diffs and summary counts."""
    from app.factory.services.repo_importer import compute_project_changes
    p = db.query(Project).filter(Project.id == project_id, Project.user_id == user.id).first()
    if not p:
        raise HTTPException(404, "Project not found")
    changes = compute_project_changes(db, project_id)
    summary = {
        "added": sum(1 for c in changes if c["status"] == "added"),
        "modified": sum(1 for c in changes if c["status"] == "modified"),
        "deleted": sum(1 for c in changes if c["status"] == "deleted"),
        "unchanged": sum(1 for c in changes if c["status"] == "unchanged"),
    }
    return {"summary": summary, "changes": changes}


@router.post("/projects/{project_id}/apply-to-source")
def apply_to_source_folder(
    project_id: str,
    body: ApplySourceRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Apply approved enhancements from the isolated sandbox back to the imported local folder."""
    from app.factory.models import Approval
    from app.factory.services.repo_importer import apply_changes_to_source

    p = db.query(Project).filter(Project.id == project_id, Project.user_id == user.id).first()
    if not p:
        raise HTTPException(404, "Project not found")
    if not body.confirm:
        raise HTTPException(400, "Explicit user confirmation (`confirm: true`) is required before writing to source folder")

    try:
        res = apply_changes_to_source(db, p, paths=body.paths, include_deletions=body.include_deletions)
    except ValueError as exc:
        raise HTTPException(400, str(exc))

    db.add(Approval(
        project_id=p.id,
        gate="apply_to_source",
        requested_by="user",
        summary=f"Applied {len(res['written'])} write(s) and {len(res['deleted'])} deletion(s) to {p.source_path}",
        status="approved",
        reason="Confirmed via Factory UI/API",
        decided_at=datetime.utcnow(),
    ))
    db.commit()
    return res


@router.get("/projects/{project_id}")
def get_project(
    project_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p = db.query(Project).filter(Project.id == project_id, Project.user_id == user.id).first()
    if not p:
        raise HTTPException(404, "Project not found")
    return _project_dict(p, db)


@router.patch("/projects/{project_id}")
def update_project(
    project_id: str,
    body: ProjectUpdate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p = db.query(Project).filter(Project.id == project_id, Project.user_id == user.id).first()
    if not p:
        raise HTTPException(404, "Project not found")
    if body.name is not None:
        p.name = body.name
    if body.description is not None:
        p.description = body.description
    p.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(p)
    return _project_dict(p, db)


@router.delete("/projects/{project_id}", status_code=204)
def delete_project(
    project_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p = db.query(Project).filter(Project.id == project_id, Project.user_id == user.id).first()
    if not p:
        raise HTTPException(404, "Project not found")
    # Remove generated workspace folder
    try:
        import shutil
        ws = project_root(project_id)
        if ws.exists():
            shutil.rmtree(ws)
    except Exception:
        pass
    db.delete(p)
    db.commit()


@router.get("/projects/{project_id}/readiness")
def get_stage_readiness(
    project_id: str,
    execution_mode: str = Query("auto"),
    selected: Optional[str] = Query(None),
    skip: Optional[str] = Query(None),
    probe_tests: bool = Query(True),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Evaluate real SDLC stage completeness & verification status for a project."""
    from app.factory.services.stage_verifier import (
        SELECTABLE_AGENTS,
        normalize_stage_list,
        verify_all_stages,
    )
    from app.factory.graph import build_forgeflow_graph

    p = db.query(Project).filter(Project.id == project_id, Project.user_id == user.id).first()
    if not p:
        raise HTTPException(404, "Project not found")

    sel_list = normalize_stage_list([s for s in (selected or "").split(",") if s.strip()]) if selected else []
    skip_list = normalize_stage_list([s for s in (skip or "").split(",") if s.strip()]) if skip else []

    checkpoint_completed: list[str] = []
    checkpoint_available = False
    try:
        snap = build_forgeflow_graph().get_state({"configurable": {"thread_id": project_id}})
        if snap and snap.values:
            checkpoint_available = True
            checkpoint_completed = list(snap.values.get("completed_stages") or [])
    except Exception:
        pass

    report = verify_all_stages(
        db,
        p,
        execution_mode=execution_mode,
        selected_stages=sel_list,
        skip_stages=skip_list,
        checkpoint_completed=checkpoint_completed,
        run_pytest_probe=probe_tests,
    )
    verified_completed = [
        s["stage"] for s in report["stages"] if s.get("completed") and s.get("valid")
    ]
    return {
        "project_id": p.id,
        "project_mode": getattr(p, "project_mode", "new") or "new",
        "execution_mode": report["execution_mode"],
        "agents": SELECTABLE_AGENTS,
        "stages": report["decisions"],
        "stage_list": report["stages"],
        "verified_completed": verified_completed,
        "planned_execute": report["to_execute"],
        "planned_skip": report["to_skip"],
        "checkpoint_available": checkpoint_available,
        "checkpoint_completed": checkpoint_completed,
    }


@router.post("/projects/{project_id}/workflow/start")
def start_workflow(
    project_id: str,
    body: Optional[WorkflowStartRequest] = Body(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Kick off the flexible SDLC pipeline in a background thread."""
    from app.factory.agents.orchestrator import start_workflow as _start
    from app.factory.services.stage_verifier import normalize_stage_list

    p = db.query(Project).filter(Project.id == project_id, Project.user_id == user.id).first()
    if not p:
        raise HTTPException(404, "Project not found")
    if not settings.api_key_configured:
        raise HTTPException(400, "AI provider not configured. Set OPENAI_API_KEY in .env")

    wf = db.query(Workflow).filter(Workflow.project_id == project_id).first()
    if not wf:
        default_stage = "repo_analysis" if getattr(p, "project_mode", "new") == "import" else "requirements"
        wf = Workflow(project_id=project_id, current_stage=default_stage)
        db.add(wf)
        db.commit()
    if wf.status == "running":
        raise HTTPException(400, "Workflow is already running")

    opts: dict = {}
    resume = False
    if body:
        exec_mode = body.execution_mode if body.execution_mode in ("auto", "sequential", "selected") else "auto"
        sel = normalize_stage_list(body.selected_stages)
        skp = normalize_stage_list(body.skip_stages)
        stop_after = body.stop_after_stage or ""
        opts = {
            "execution_mode": exec_mode,
            "selected_stages": sel,
            "skip_stages": skp,
            "stop_after_stage": stop_after,
            "force_rerun": body.force_rerun,
        }
        if body.max_debug_retries is not None:
            opts["max_debug_retries"] = body.max_debug_retries
        if body.max_replans is not None:
            opts["max_replans"] = body.max_replans
        resume = bool(body.resume)
        wf.execution_mode = exec_mode
        wf.selected_stages = sel
        wf.skip_stages = skp
        wf.stop_after_stage = stop_after
        db.commit()

    _start(project_id, options=opts, resume=resume)
    return {
        "success": True,
        "message": "Workflow started",
        "execution_mode": opts.get("execution_mode", getattr(wf, "execution_mode", "auto") or "auto"),
    }


@router.post("/projects/{project_id}/workflow/stop")
def stop_workflow_endpoint(
    project_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Gracefully stop the workflow at the next stage boundary and preserve its LangGraph checkpoint."""
    from app.factory.agents.orchestrator import stop_workflow as _stop
    p = db.query(Project).filter(Project.id == project_id, Project.user_id == user.id).first()
    if not p:
        raise HTTPException(404, "Project not found")
    _stop(project_id)
    wf = db.query(Workflow).filter(Workflow.project_id == project_id).first()
    if wf and wf.status == "running":
        wf.status = "stopping"
        db.commit()
    return {"success": True, "message": "Stop requested; checkpoint will be preserved"}


@router.post("/projects/{project_id}/workflow/cancel")
def cancel_workflow(
    project_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from app.factory.agents.orchestrator import cancel_workflow as _cancel
    p = db.query(Project).filter(Project.id == project_id, Project.user_id == user.id).first()
    if not p:
        raise HTTPException(404, "Project not found")
    _cancel(project_id)
    wf = db.query(Workflow).filter(Workflow.project_id == project_id).first()
    if wf:
        wf.status = "cancelled"
        db.commit()
    return {"success": True}


@router.post("/projects/{project_id}/workflow/pause")
def pause_workflow(
    project_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from app.factory.agents.orchestrator import pause_workflow as _pause
    p = db.query(Project).filter(Project.id == project_id, Project.user_id == user.id).first()
    if not p:
        raise HTTPException(404, "Project not found")
    _pause(project_id)
    wf = db.query(Workflow).filter(Workflow.project_id == project_id).first()
    if wf:
        wf.status = "paused"
        db.commit()
    return {"success": True}


@router.post("/projects/{project_id}/workflow/resume")
def resume_workflow(
    project_id: str,
    body: Optional[WorkflowResumeRequest] = Body(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Resume a paused run, or resume a stopped/failed/cancelled run from its LangGraph checkpoint."""
    from app.factory.agents.orchestrator import resume_workflow as _resume, start_workflow as _start
    from app.factory.services.stage_verifier import normalize_stage_list

    p = db.query(Project).filter(Project.id == project_id, Project.user_id == user.id).first()
    if not p:
        raise HTTPException(404, "Project not found")
    wf = db.query(Workflow).filter(Workflow.project_id == project_id).first()
    if not wf:
        raise HTTPException(400, "Workflow has not been initialized yet")

    if wf.status == "paused":
        _resume(project_id)
        wf.status = "running"
        db.commit()
        return {"success": True, "message": "Paused workflow resumed"}

    if wf.status == "running":
        raise HTTPException(400, "Workflow is already running")

    if not settings.api_key_configured:
        raise HTTPException(400, "AI provider not configured. Set OPENAI_API_KEY in .env")

    opts: dict = {
        "execution_mode": getattr(wf, "execution_mode", "auto") or "auto",
        "selected_stages": list(getattr(wf, "selected_stages", None) or []),
        "skip_stages": list(getattr(wf, "skip_stages", None) or []),
        "stop_after_stage": body.stop_after_stage if body else "",
    }
    if body:
        if body.execution_mode and body.execution_mode in ("auto", "sequential", "selected"):
            opts["execution_mode"] = body.execution_mode
            wf.execution_mode = body.execution_mode
        if body.selected_stages is not None:
            opts["selected_stages"] = normalize_stage_list(body.selected_stages)
            wf.selected_stages = opts["selected_stages"]
        if body.skip_stages is not None:
            opts["skip_stages"] = normalize_stage_list(body.skip_stages)
            wf.skip_stages = opts["skip_stages"]
        wf.stop_after_stage = body.stop_after_stage or ""
        db.commit()

    _start(project_id, options=opts, resume=True)
    return {"success": True, "message": "Workflow resumed from checkpoint"}


@router.post("/projects/{project_id}/tests/rerun")
def rerun_failed_tests(
    project_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Manually rerun the previously-failed tests."""
    from app.factory.agents.qa import QA_Agent
    p = db.query(Project).filter(Project.id == project_id, Project.user_id == user.id).first()
    if not p:
        raise HTTPException(404, "Project not found")
    qa = QA_Agent(project_id, db)
    result = qa.rerun_failed(project_id)
    # Update stored statuses
    from app.factory.models import TestCase as TC
    for tc in db.query(TC).filter(TC.project_id == project_id).all():
        if tc.name in result["tests"]:
            tc.status = result["tests"][tc.name]["status"]
            tc.last_run_output = result["tests"][tc.name].get("output", "")[:1500]
            tc.run_count += 1
    db.commit()
    return result


@router.get("/projects/{project_id}/events")
async def stream_events(
    project_id: str,
    user: User = Depends(get_current_user),
):
    from fastapi.responses import StreamingResponse
    return StreamingResponse(
        event_bus.stream(project_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/projects/{project_id}/export")
def export_project(
    project_id: str,
    token: str = "",
    request: Request = None,
    db: Session = Depends(get_db),
):
    """Download generated project as ZIP (real files from the workspace).

    Auth accepts either the Authorization header (normal fetch) or a
    ?token= query param (used by window.open for direct download).
    Tokens are CodePilot (P1) JWTs — resolved against CodePilot's user
    table, then mapped to the matching Factory user by email.
    """
    from app.services.auth_service import get_user_from_token as cp_user_from_token
    from app.database import SessionLocal as CPSessionLocal
    from app.factory.models.user import User as FactoryUser

    raw_token = None
    if request is not None and hasattr(request, "headers"):
        auth_header = request.headers.get("authorization")
        if auth_header and auth_header.lower().startswith("bearer "):
            raw_token = auth_header[7:].strip()
    if raw_token is None:
        raw_token = token or None
    if not raw_token:
        raise HTTPException(401, "Not authenticated")

    # Resolve the CodePilot identity, then map to the Factory user row
    cp_db = CPSessionLocal()
    try:
        cp_user = cp_user_from_token(cp_db, raw_token)
    finally:
        cp_db.close()
    if cp_user is None:
        raise HTTPException(401, "Token invalid or expired")
    user = db.query(FactoryUser).filter(FactoryUser.email == cp_user.email).first()
    if user is None:
        raise HTTPException(401, "Factory user not provisioned for this account")

    p = db.query(Project).filter(Project.id == project_id, Project.user_id == user.id).first()
    if not p:
        raise HTTPException(404, "Project not found")

    ws = project_root(project_id)
    if not ws.exists():
        raise HTTPException(400, "No generated files to export")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for fpath in ws.rglob("*"):
            if fpath.is_file() and "__pycache__" not in fpath.parts and ".pytest_cache" not in fpath.parts:
                arcname = str(fpath.relative_to(ws))
                zf.write(fpath, arcname)

    buf.seek(0)
    filename = p.name.replace(" ", "_") or "project"
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}.zip"'},
    )


@router.get("/projects/{project_id}/timeline")
def project_timeline(
    project_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Full agent execution timeline for workflow replay."""
    p = db.query(Project).filter(Project.id == project_id, Project.user_id == user.id).first()
    if not p:
        raise HTTPException(404, "Project not found")
    execs = (
        db.query(AgentExecution)
        .filter(AgentExecution.project_id == project_id)
        .order_by(AgentExecution.created_at.asc())
        .all()
    )
    return [
        {
            "id": e.id,
            "agent_name": e.agent_name,
            "stage": e.stage,
            "action": e.action,
            "input_summary": e.input_summary,
            "output_summary": e.output_summary,
            "status": e.status,
            "handoff_to": e.handoff_to,
            "duration_seconds": e.duration_seconds,
            "tokens_in": e.tokens_in,
            "tokens_out": e.tokens_out,
            "error": e.error,
            "created_at": e.created_at.isoformat() if e.created_at else None,
        }
        for e in execs
    ]
