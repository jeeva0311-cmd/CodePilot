"""Workflow + AgentTask models — the SDLC pipeline state."""
import uuid
from datetime import datetime
from sqlalchemy import Column, String, Text, DateTime, Integer, Float, JSON
from app.factory.db import Base


def _uuid():
    return str(uuid.uuid4())


class Workflow(Base):
    __tablename__ = "workflows"

    id = Column(String, primary_key=True, default=_uuid)
    project_id = Column(String, nullable=False, index=True)
    current_stage = Column(String(48), default="requirements")  # see STAGES
    status = Column(String(24), default="idle")   # idle|running|paused|stopped|awaiting_approval|completed|failed|cancelled
    execution_mode = Column(String(24), default="auto")  # auto|sequential|selected
    selected_stages = Column(JSON, default=list)
    skip_stages = Column(JSON, default=list)
    skipped_stages = Column(JSON, default=list)
    stage_decisions = Column(JSON, default=dict)
    stop_after_stage = Column(String(48), default="")
    checkpoint_thread_id = Column(String(64), default="")
    step_count = Column(Integer, default=0)
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    error = Column(Text, default="")


class AgentTask(Base):
    __tablename__ = "agent_tasks"

    id = Column(String, primary_key=True, default=_uuid)
    workflow_id = Column(String, nullable=True, index=True)
    project_id = Column(String, nullable=False, index=True)
    agent_name = Column(String(48), nullable=False)   # product_analyst|architect|planner|coder|qa|debugger|docs|security
    task_type = Column(String(64), default="")          # e.g. analyze_requirements, generate_code
    title = Column(String(256), default="")
    description = Column(Text, default="")
    assigned_to = Column(String(48), default="")        # agent name
    depends_on = Column(JSON, default=list)             # task ids
    status = Column(String(24), default="pending")       # pending|running|completed|failed|skipped|awaiting_approval
    result_summary = Column(Text, default="")
    output = Column(JSON, default=dict)                  # structured output
    retries = Column(Integer, default=0)
    duration_seconds = Column(Float, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    completed_at = Column(DateTime, nullable=True)
