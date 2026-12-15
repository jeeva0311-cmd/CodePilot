"""Project endpoints — CRUD, workflow control, blueprint, export."""
import io
import os
import zipfile
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from pydantic import BaseModel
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


class ProjectUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None


def _project_dict(p: Project, db: Session) -> dict:
    wf = db.query(Workflow).filter(Workflow.project_id == p.id).first()
    files = db.query(GeneratedFile).filter(GeneratedFile.project_id == p.id).count()
    return {
        "id": p.id,
        "user_id": p.user_id,
        "name": p.name,
        "description": p.description,
        "status": p.status,
        "workflow_stage": wf.current_stage if wf else None,
        "workflow_status": wf.status if wf else None,
        "quality_score": p.quality_score,
        "quality_breakdown": p.quality_breakdown or {},
        "blueprint": p.blueprint or {},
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


@router.post("/projects/{project_id}/workflow/start")
def start_workflow(
    project_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Kick off the SDLC pipeline in a background thread."""
    from app.factory.agents.orchestrator import start_workflow as _start
    p = db.query(Project).filter(Project.id == project_id, Project.user_id == user.id).first()
    if not p:
        raise HTTPException(404, "Project not found")
    if not settings.api_key_configured:
        raise HTTPException(400, "AI provider not configured. Set OPENAI_API_KEY in .env")

    wf = db.query(Workflow).filter(Workflow.project_id == project_id).first()
    if not wf:
        wf = Workflow(project_id=project_id, current_stage="requirements")
        db.add(wf)
        db.commit()
    if wf.status == "running":
        raise HTTPException(400, "Workflow is already running")

    _start(project_id)
    return {"success": True, "message": "Workflow started"}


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
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from app.factory.agents.orchestrator import resume_workflow as _resume
    p = db.query(Project).filter(Project.id == project_id, Project.user_id == user.id).first()
    if not p:
        raise HTTPException(404, "Project not found")
    _resume(project_id)
    wf = db.query(Workflow).filter(Workflow.project_id == project_id).first()
    if wf:
        wf.status = "running"
        db.commit()
    return {"success": True}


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
