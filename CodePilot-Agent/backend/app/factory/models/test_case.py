"""TestCase model — output of the QA Agent, with real execution results."""
import uuid
from datetime import datetime
from sqlalchemy import Column, String, Text, DateTime, Integer, JSON
from app.factory.db import Base


def _uuid():
    return str(uuid.uuid4())


class TestCase(Base):
    __tablename__ = "test_cases"

    id = Column(String, primary_key=True, default=_uuid)
    project_id = Column(String, nullable=False, index=True)
    name = Column(String(256), nullable=False)
    description = Column(Text, default="")
    file_path = Column(Text, default="")               # test file the code lives in
    linked_requirement = Column(String(32), default="")  # FR-1 etc.
    status = Column(String(16), default="pending")     # pending|passed|failed|skipped
    last_run_output = Column(Text, default="")          # actual pytest output
    run_count = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
