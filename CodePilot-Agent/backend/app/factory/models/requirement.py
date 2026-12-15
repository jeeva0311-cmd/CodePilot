"""Requirement model — output of the Product Analyst Agent."""
import uuid
from datetime import datetime
from sqlalchemy import Column, String, Text, DateTime, Integer, JSON
from app.factory.db import Base


def _uuid():
    return str(uuid.uuid4())


class Requirement(Base):
    __tablename__ = "requirements"

    id = Column(String, primary_key=True, default=_uuid)
    project_id = Column(String, nullable=False, index=True)
    kind = Column(String(16), default="functional")   # functional | non_functional
    code = Column(String(16), default="")              # FR-1, NFR-1 …
    title = Column(String(256), default="")
    description = Column(Text, default="")
    user_story = Column(Text, default="")
    acceptance_criteria = Column(JSON, default=list)  # list of strings
    priority = Column(String(16), default="must")     # must|should|could|wont
    risk_notes = Column(Text, default="")              # detected ambiguity/missing info
    approved = Column(String(16), default="pending")   # pending|approved|rejected
    order_index = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.utcnow)
