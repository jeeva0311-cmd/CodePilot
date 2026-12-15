"""AgentExecution model — every LLM call and handoff, for timeline & replay."""
import uuid
from datetime import datetime
from sqlalchemy import Column, String, Text, DateTime, Integer, Float, JSON
from app.factory.db import Base


def _uuid():
    return str(uuid.uuid4())


class AgentExecution(Base):
    __tablename__ = "agent_executions"

    id = Column(String, primary_key=True, default=_uuid)
    project_id = Column(String, nullable=False, index=True)
    workflow_id = Column(String, nullable=True)
    task_id = Column(String, nullable=True)              # AgentTask.id
    agent_name = Column(String(48), nullable=False)
    stage = Column(String(48), default="")               # SDLC stage
    action = Column(String(64), default="")              # e.g. "analyze", "generate_code", "fix_bug"
    input_summary = Column(Text, default="")             # what the agent was given
    output_summary = Column(Text, default="")            # concise result
    output = Column(JSON, default=dict)                   # full structured output
    status = Column(String(16), default="completed")     # running|completed|failed|awaiting_approval
    handoff_to = Column(String(48), default="")           # next agent receiving this output
    duration_seconds = Column(Float, nullable=True)
    tokens_in = Column(Integer, nullable=True)
    tokens_out = Column(Integer, nullable=True)
    error = Column(Text, default="")
    created_at = Column(DateTime, default=datetime.utcnow)
