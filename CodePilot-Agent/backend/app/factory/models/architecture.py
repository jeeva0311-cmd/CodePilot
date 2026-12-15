"""Architecture model — output of the Architecture Agent (with debate alternatives)."""
import uuid
from datetime import datetime
from sqlalchemy import Column, String, Text, DateTime, JSON
from app.factory.db import Base


def _uuid():
    return str(uuid.uuid4())


class ArchitectureDecision(Base):
    __tablename__ = "architecture_decisions"

    id = Column(String, primary_key=True, default=_uuid)
    project_id = Column(String, nullable=False, index=True)
    style = Column(String(128), default="")            # e.g. "layered monolith"
    tech_stack = Column(JSON, default=list)            # [{name, purpose, reason}]
    components = Column(JSON, default=list)            # component descriptions
    database_schema = Column(Text, default="")          # SQL or diagram description
    api_plan = Column(JSON, default=list)              # endpoint list
    project_structure = Column(JSON, default=list)     # planned file tree
    diagrams = Column(Text, default="")                 # mermaid diagram source
    rationale = Column(Text, default="")               # explanation of decisions

    # Agent Debate: alternatives considered before final decision
    alternatives = Column(JSON, default=list)          # [{name, pros, cons, verdict}]
    final_choice = Column(Text, default="")            # justified final decision

    status = Column(String(16), default="pending")    # pending|approved|rejected
    created_at = Column(DateTime, default=datetime.utcnow)
