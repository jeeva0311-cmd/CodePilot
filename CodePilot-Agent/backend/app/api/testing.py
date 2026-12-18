"""
Autonomous E2E Testing & Self-Healing API endpoints.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.auth import get_current_user
from app.database import get_db
from app.models.user import User
from app.services.event_bus import event_bus
from app.testing.models import E2EHealAttempt, E2ETestCaseResult, E2ETestRun
from app.testing.runner import start_testing_run, stop_run
from app.testing.target import artifacts_root

router = APIRouter()


class StartTestingRunRequest(BaseModel):
    target_url: str = "http://127.0.0.1:8000"
    suites: list[str] = Field(default_factory=lambda: ["backend", "api_integration", "frontend", "journeys"])
    auto_heal: bool = True
    max_heal_attempts: int = 2
    journey_mode: str = "fast"  # fast | full


def _run_summary_dict(r: E2ETestRun) -> dict:
    return {
        "id": r.id,
        "user_id": r.user_id,
        "status": r.status,
        "target_url": r.target_url,
        "suites": list(r.suites or []),
        "auto_heal": bool(r.auto_heal),
        "max_heal_attempts": r.max_heal_attempts,
        "heal_attempts": r.heal_attempts,
        "journey_mode": r.journey_mode or "fast",
        "current_phase": r.current_phase,
        "total_tests": r.total_tests,
        "passed_tests": r.passed_tests,
        "failed_tests": r.failed_tests,
        "fixed_count": r.fixed_count,
        "blocked_count": r.blocked_count,
        "summary": r.summary,
        "error": r.error,
        "duration_seconds": r.duration_seconds,
        "started_at": r.started_at.isoformat() if r.started_at else None,
        "completed_at": r.completed_at.isoformat() if r.completed_at else None,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


def _case_dict(c: E2ETestCaseResult) -> dict:
    return {
        "id": c.id,
        "suite": c.suite,
        "name": c.name,
        "category": c.category,
        "status": c.status,
        "severity": c.severity,
        "duration_ms": c.duration_ms,
        "error_message": c.error_message,
        "stack_trace": c.stack_trace,
        "console_errors": list(c.console_errors or []),
        "network_failures": list(c.network_failures or []),
        "layout_issues": list(c.layout_issues or []),
        "evidence": dict(c.evidence_json or {}),
        "screenshot_url": f"/api/testing/artifacts/{c.run_id}/{c.screenshot_path}" if c.screenshot_path else "",
        "root_cause": c.root_cause,
        "proposed_fix": c.proposed_fix,
        "fix_applied": bool(c.fix_applied),
        "healed_files": list(c.healed_files or []),
    }


def _heal_dict(h: E2EHealAttempt) -> dict:
    return {
        "id": h.id,
        "case_id": h.case_id,
        "case_name": h.case_name,
        "attempt_number": h.attempt_number,
        "severity": h.severity,
        "root_cause": h.root_cause,
        "diagnosis": dict(h.diagnosis_json or {}),
        "files_modified": list(h.files_modified or []),
        "diff_preview": h.diff_preview,
        "status": h.status,
        "regression_passed": bool(h.regression_passed),
        "created_at": h.created_at.isoformat() if h.created_at else None,
    }


@router.get("/testing/runs")
def list_testing_runs(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    runs = (
        db.query(E2ETestRun)
        .filter((E2ETestRun.user_id == user.id) | (E2ETestRun.user_id.is_(None)))
        .order_by(E2ETestRun.created_at.desc())
        .limit(25)
        .all()
    )
    return [_run_summary_dict(r) for r in runs]


@router.post("/testing/runs", status_code=201)
def create_testing_run(
    body: Optional[StartTestingRunRequest] = Body(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    req = body or StartTestingRunRequest()
    allowed_suites = [s for s in req.suites if s in ("backend", "api_integration", "frontend", "journeys")]
    if not allowed_suites:
        raise HTTPException(400, "At least one valid suite must be selected")

    run = E2ETestRun(
        user_id=user.id,
        status="pending",
        target_url=req.target_url or "http://127.0.0.1:8000",
        suites=allowed_suites,
        auto_heal=req.auto_heal,
        max_heal_attempts=max(0, min(req.max_heal_attempts, 5)),
        journey_mode=req.journey_mode if req.journey_mode in ("fast", "full") else "fast",
    )
    db.add(run)
    db.commit()
    db.refresh(run)

    start_testing_run(run.id)
    return _run_summary_dict(run)


@router.get("/testing/runs/{run_id}")
def get_testing_run(
    run_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    run = db.query(E2ETestRun).filter(E2ETestRun.id == run_id).first()
    if not run:
        raise HTTPException(404, "Test run not found")
    if run.user_id and run.user_id != user.id:
        raise HTTPException(403, "Access denied")

    out = _run_summary_dict(run)
    out["cases"] = [_case_dict(c) for c in run.cases]
    out["heal_attempts_log"] = [_heal_dict(h) for h in run.heal_logs]
    return out


@router.post("/testing/runs/{run_id}/stop")
def stop_testing_run_endpoint(
    run_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    run = db.query(E2ETestRun).filter(E2ETestRun.id == run_id).first()
    if not run:
        raise HTTPException(404, "Test run not found")
    if run.user_id and run.user_id != user.id:
        raise HTTPException(403, "Access denied")
    stop_run(run_id)
    if run.status in ("running", "healing"):
        run.status = "stopping"
        db.commit()
    return {"success": True, "message": "Stop requested; checkpoint will be preserved"}


@router.post("/testing/runs/{run_id}/resume")
def resume_testing_run_endpoint(
    run_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    run = db.query(E2ETestRun).filter(E2ETestRun.id == run_id).first()
    if not run:
        raise HTTPException(404, "Test run not found")
    if run.user_id and run.user_id != user.id:
        raise HTTPException(403, "Access denied")
    if run.status in ("running", "healing"):
        raise HTTPException(400, "Test run is already running")
    start_testing_run(run_id, resume=True)
    return {"success": True, "message": "Resumed test run from checkpoint"}


@router.post("/testing/runs/{run_id}/rerun-failed")
def rerun_failed_suites(
    run_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    run = db.query(E2ETestRun).filter(E2ETestRun.id == run_id).first()
    if not run:
        raise HTTPException(404, "Test run not found")
    if run.user_id and run.user_id != user.id:
        raise HTTPException(403, "Access denied")
    if run.status in ("running", "healing"):
        raise HTTPException(400, "Test run is already running")

    failed_suites = list(dict.fromkeys(
        c.suite for c in run.cases if c.status in ("failed", "blocked")
    )) or list(run.suites or ["backend", "api_integration", "frontend", "journeys"])
    start_testing_run(run_id, rerun_only_suites=failed_suites)
    return {"success": True, "suites": failed_suites}


@router.get("/testing/runs/{run_id}/events")
async def stream_testing_events(run_id: str):
    return StreamingResponse(
        event_bus.stream(run_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/testing/artifacts/{run_id}/{filename}")
def get_testing_artifact(run_id: str, filename: str):
    safe_name = Path(filename).name
    if safe_name != filename or ".." in filename:
        raise HTTPException(400, "Invalid artifact filename")
    root = artifacts_root(run_id).resolve()
    target = (root / safe_name).resolve()
    if not str(target).startswith(str(root)) or not target.is_file():
        raise HTTPException(404, "Artifact not found")
    return FileResponse(str(target))
