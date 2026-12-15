"""ProjectMemory model — persistent context across SDLC stages."""
import uuid
from datetime import datetime
from sqlalchemy import Column, String, Text, DateTime
from app.factory.db import Base


def _uuid():
    return str(uuid.uuid4())


class ProjectMemory(Base):
    __tablename__ = "project_memory"

    id = Column(String, primary_key=True, default=_uuid)
    project_id = Column(String, nullable=False, index=True)
    memory_type = Column(String(32), nullable=False)  # decision|convention|error|fix|context
    key = Column(String(128), default="")
    content = Column(Text, default="")
    created_by = Column(String(48), default="")
    created_at = Column(DateTime, default=datetime.utcnow)
