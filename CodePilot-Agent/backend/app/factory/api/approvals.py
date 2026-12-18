"""Approval endpoints — list pending, decide."""
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from pydantic import BaseModel
from typing import Optional

from app.factory.db import get_db
from app.factory.models import Approval, Project
from app.factory.models.user import User
from app.factory.bridge import get_current_user
from app.factory.services.approval_service import approval_service
from app.factory.services.event_bus import event_bus

router = APIRouter()


class DecisionRequest(BaseModel):
    decision: str  # approved | rejected
    reason: Optional[str] = ""


@router.get("/projects/{project_id}/approvals")
def list_approvals(
    project_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    p = db.query(Project).filter(Project.id == project_id, Project.user_id == user.id).first()
    if not p:
        raise HTTPException(404, "Project not found")
    items = (
        db.query(Approval)
        .filter(Approval.project_id == project_id)
        .order_by(Approval.created_at.desc())
        .all()
    )
    return [
        {
            "id": a.id,
            "gate": a.gate,
            "requested_by": a.requested_by,
            "summary": a.summary,
            "payload": a.payload,
            "status": a.status,
            "reason": a.reason,
            "created_at": a.created_at.isoformat() if a.created_at else None,
            "decided_at": a.decided_at.isoformat() if a.decided_at else None,
        }
        for a in items
    ]


@router.post("/approvals/{approval_id}/decide")
def decide_approval(
    approval_id: str,
    body: DecisionRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    item = db.query(Approval).filter(Approval.id == approval_id).first()
    if not item:
        raise HTTPException(404, "Approval request not found")
    proj = db.query(Project).filter(Project.id == item.project_id, Project.user_id == user.id).first()
    if not proj:
        raise HTTPException(404, "Project not found")
    if item.status != "pending":
        raise HTTPException(400, f"Approval already {item.status}")
    if body.decision not in ("approved", "rejected"):
        raise HTTPException(400, "decision must be 'approved' or 'rejected'")

    item.status = body.decision
    item.decided_at = datetime.utcnow()
    item.reason = body.reason or ""
    db.commit()

    approval_service.signal(approval_id, body.decision)
    event_bus.publish(
        item.project_id,
        "approval_resolved",
        {"approval_id": approval_id, "gate": item.gate, "decision": body.decision},
    )
    return {"success": True, "decision": body.decision}
