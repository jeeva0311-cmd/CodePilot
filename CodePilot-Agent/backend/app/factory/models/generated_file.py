"""GeneratedFile model — actual files created by the Coding Agent."""
import uuid
from datetime import datetime
from sqlalchemy import Column, String, Text, DateTime, Integer
from app.factory.db import Base


def _uuid():
    return str(uuid.uuid4())


class GeneratedFile(Base):
    __tablename__ = "generated_files"

    id = Column(String, primary_key=True, default=_uuid)
    project_id = Column(String, nullable=False, index=True)
    path = Column(Text, nullable=False)                 # relative path in project workspace
    language = Column(String(32), default="")
    content = Column(Text, default="")                  # current content
    previous_content = Column(Text, default="")         # for diff viewer
    created_by = Column(String(48), default="coder")   # agent that created it
    modified_by = Column(String(48), default="")
    version = Column(String(16), default="1")
    change_count = Column(Integer, default=1)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
