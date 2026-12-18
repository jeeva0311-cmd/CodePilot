"""
Agent data endpoints — expose every artifact the agents produced:
requirements, architecture, tasks, files, tests, bugs, docs, memory.
"""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from pydantic import BaseModel
from typing import Optional

from app.factory.db import get_db
from app.factory.models import (
    Project, Requirement, ArchitectureDecision, AgentTask,
    GeneratedFile, FileVersion, TestCase, BugReport, Documentation, ProjectMemory,
)
from app.factory.models.user import User
from app.factory.bridge import get_current_user
from app.factory.security import project_root
from app.factory.services.repo_importer import (
    upsert_workspace_file,
    rollback_file,
    rollback_project_to_baseline,
)

router = APIRouter()


def _require_project(project_id: str, user: User, db: Session) -> Project:
    p = db.query(Project).filter(Project.id == project_id, Project.user_id == user.id).first()
    if not p:
        raise HTTPException(404, "Project not found")
    return p


# ── Requirements ─────────────────────────────────────────────────────────────
@router.get("/projects/{project_id}/requirements")
def get_requirements(project_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_project(project_id, user, db)
    items = (
        db.query(Requirement)
        .filter(Requirement.project_id == project_id)
        .order_by(Requirement.order_index.asc())
        .all()
    )
    return [
        {
            "id": r.id, "kind": r.kind, "code": r.code, "title": r.title,
            "description": r.description, "user_story": r.user_story,
            "acceptance_criteria": r.acceptance_criteria or [],
            "priority": r.priority, "risk_notes": r.risk_notes,
            "approved": r.approved, "order_index": r.order_index,
        }
        for r in items
    ]


class RequirementUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    user_story: Optional[str] = None
    acceptance_criteria: Optional[list] = None
    priority: Optional[str] = None
    approved: Optional[str] = None  # pending|approved|rejected


@router.patch("/requirements/{req_id}")
def update_requirement(
    req_id: str,
    body: RequirementUpdate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    r = db.query(Requirement).filter(Requirement.id == req_id).first()
    if not r:
        raise HTTPException(404, "Requirement not found")
    # Ownership check via project
    _require_project(r.project_id, user, db)
    if body.title is not None: r.title = body.title
    if body.description is not None: r.description = body.description
    if body.user_story is not None: r.user_story = body.user_story
    if body.acceptance_criteria is not None: r.acceptance_criteria = body.acceptance_criteria
    if body.priority is not None: r.priority = body.priority
    if body.approved is not None: r.approved = body.approved
    db.commit()
    return {"success": True}


# ── Architecture ─────────────────────────────────────────────────────────────
@router.get("/projects/{project_id}/architecture")
def get_architecture(project_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_project(project_id, user, db)
    a = db.query(ArchitectureDecision).filter(ArchitectureDecision.project_id == project_id).first()
    if not a:
        return None
    return {
        "id": a.id, "style": a.style, "tech_stack": a.tech_stack or [],
        "components": a.components or [], "database_schema": a.database_schema,
        "api_plan": a.api_plan or [], "project_structure": a.project_structure or [],
        "diagrams": a.diagrams, "rationale": a.rationale,
        "alternatives": a.alternatives or [], "final_choice": a.final_choice,
        "status": a.status,
    }


# ── Agent tasks / plan ───────────────────────────────────────────────────────
@router.get("/projects/{project_id}/tasks")
def get_tasks(project_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_project(project_id, user, db)
    tasks = (
        db.query(AgentTask)
        .filter(AgentTask.project_id == project_id)
        .order_by(AgentTask.created_at.asc())
        .all()
    )
    return [
        {
            "id": t.id, "agent_name": t.agent_name, "task_type": t.task_type,
            "title": t.title, "description": t.description,
            "assigned_to": t.assigned_to, "depends_on": t.depends_on or [],
            "status": t.status, "result_summary": t.result_summary,
            "retries": t.retries, "duration_seconds": t.duration_seconds,
        }
        for t in tasks
    ]


# ── Generated files ──────────────────────────────────────────────────────────
@router.get("/projects/{project_id}/files")
def list_files(project_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_project(project_id, user, db)
    files = (
        db.query(GeneratedFile)
        .filter(GeneratedFile.project_id == project_id)
        .order_by(GeneratedFile.path.asc())
        .all()
    )
    return [
        {
            "id": f.id, "path": f.path, "language": f.language,
            "created_by": f.created_by, "modified_by": f.modified_by,
            "version": f.version, "change_count": f.change_count,
            "size": len(f.content or ""),
            "updated_at": f.updated_at.isoformat() if f.updated_at else None,
        }
        for f in files
    ]


@router.get("/projects/{project_id}/files/content")
def file_content(
    project_id: str,
    path: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _require_project(project_id, user, db)
    f = (
        db.query(GeneratedFile)
        .filter(GeneratedFile.project_id == project_id, GeneratedFile.path == path)
        .first()
    )
    if not f:
        raise HTTPException(404, f"File not found: {path}")
    return {
        "path": f.path, "content": f.content,
        "previous_content": f.previous_content, "language": f.language,
    }


class FileSaveRequest(BaseModel):
    path: str
    content: str


class FileRollbackRequest(BaseModel):
    path: Optional[str] = None
    target_version: Optional[int] = None


@router.post("/projects/{project_id}/files/save")
def save_file(
    project_id: str,
    body: FileSaveRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """User-edited file — persists to DB, FileVersion history, and the real workspace."""
    _require_project(project_id, user, db)
    try:
        res = upsert_workspace_file(
            db, project_id, body.path, body.content, author="user", summary="Edited in Factory UI",
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"success": True, **res}


@router.get("/projects/{project_id}/files/history")
def file_history(
    project_id: str,
    path: Optional[str] = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return immutable version history for one file or all files in the project."""
    _require_project(project_id, user, db)
    q = db.query(FileVersion).filter(FileVersion.project_id == project_id)
    if path:
        norm = path.replace("\\", "/").lstrip("/")
        q = q.filter(FileVersion.file_path == norm)
    rows = q.order_by(FileVersion.file_path.asc(), FileVersion.version_number.desc()).all()
    return [
        {
            "id": v.id,
            "path": v.file_path,
            "version_number": v.version_number,
            "action": v.action,
            "author": v.author,
            "summary": v.summary,
            "size": len(v.content or ""),
            "content": v.content if path else (v.content or "")[:500],
            "previous_content": v.previous_content if path else "",
            "created_at": v.created_at.isoformat() if v.created_at else None,
        }
        for v in rows
    ]


@router.post("/projects/{project_id}/files/rollback")
def rollback_project_files(
    project_id: str,
    body: FileRollbackRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Roll back one file to a target version (or whole project to baseline)."""
    _require_project(project_id, user, db)
    try:
        if body.path:
            res = rollback_file(db, project_id, body.path, target_version=body.target_version)
            return {"success": True, **res}
        return rollback_project_to_baseline(db, project_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


# ── Tests ────────────────────────────────────────────────────────────────────
@router.get("/projects/{project_id}/tests")
def get_tests(project_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_project(project_id, user, db)
    tests = (
        db.query(TestCase)
        .filter(TestCase.project_id == project_id)
        .order_by(TestCase.name.asc())
        .all()
    )
    return [
        {
            "id": t.id, "name": t.name, "description": t.description,
            "file_path": t.file_path, "linked_requirement": t.linked_requirement,
            "status": t.status, "last_run_output": t.last_run_output[:2000] if t.last_run_output else "",
            "run_count": t.run_count,
        }
        for t in tests
    ]


# ── Bugs ─────────────────────────────────────────────────────────────────────
@router.get("/projects/{project_id}/bugs")
def get_bugs(project_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_project(project_id, user, db)
    bugs = (
        db.query(BugReport)
        .filter(BugReport.project_id == project_id)
        .order_by(BugReport.created_at.asc())
        .all()
    )
    return [
        {
            "id": b.id, "title": b.title, "severity": b.severity,
            "description": b.description, "root_cause": b.root_cause,
            "affected_files": b.affected_files or [], "suggested_fix": b.suggested_fix,
            "applied_fix": b.applied_fix, "fix_attempts": b.fix_attempts,
            "status": b.status, "test_name": b.test_name,
            "error_output": b.error_output[:2000] if b.error_output else "",
        }
        for b in bugs
    ]


# ── Documentation ────────────────────────────────────────────────────────────
@router.get("/projects/{project_id}/docs")
def get_docs(project_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_project(project_id, user, db)
    docs = (
        db.query(Documentation)
        .filter(Documentation.project_id == project_id)
        .all()
    )
    return [
        {
            "id": d.id, "doc_type": d.doc_type, "title": d.title,
            "content": d.content,
        }
        for d in docs
    ]


# ── Project memory ───────────────────────────────────────────────────────────
@router.get("/projects/{project_id}/memory")
def get_memory(project_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_project(project_id, user, db)
    mems = (
        db.query(ProjectMemory)
        .filter(ProjectMemory.project_id == project_id)
        .order_by(ProjectMemory.created_at.desc())
        .all()
    )
    return [
        {
            "id": m.id, "memory_type": m.memory_type, "key": m.key,
            "content": m.content, "created_by": m.created_by,
        }
        for m in mems
    ]
