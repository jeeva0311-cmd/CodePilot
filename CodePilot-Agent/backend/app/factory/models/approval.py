"""Approval model — human-in-the-loop gates."""
import uuid
from datetime import datetime
from sqlalchemy import Column, String, Text, DateTime
from app.factory.db import Base


def _uuid():
    return str(uuid.uuid4())


class Approval(Base):
    __tablename__ = "approvals"

    id = Column(String, primary_key=True, default=_uuid)
    project_id = Column(String, nullable=False, index=True)
    workflow_id = Column(String, nullable=True)
    gate = Column(String(48), nullable=False)   # requirements|architecture|risky_command|file_overwrite|destructive_fix
    requested_by = Column(String(48), default="")   # agent name
    summary = Column(Text, default="")
    payload = Column(Text, default="{}")             # JSON string — what is being approved
    status = Column(String(16), default="pending")   # pending|approved|rejected|timeout
    reason = Column(Text, default="")
    created_at = Column(DateTime, default=datetime.utcnow)
    decided_at = Column(DateTime, nullable=True)
