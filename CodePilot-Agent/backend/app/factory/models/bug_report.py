"""BugReport model — issues found by QA, fixed by Debugging Agent."""
import uuid
from datetime import datetime
from sqlalchemy import Column, String, Text, DateTime, Integer, JSON
from app.factory.db import Base


def _uuid():
    return str(uuid.uuid4())


class BugReport(Base):
    __tablename__ = "bug_reports"

    id = Column(String, primary_key=True, default=_uuid)
    project_id = Column(String, nullable=False, index=True)
    title = Column(String(256), default="")
    severity = Column(String(16), default="medium")    # critical|high|medium|low
    description = Column(Text, default="")
    root_cause = Column(Text, default="")              # debugger's analysis
    affected_files = Column(JSON, default=list)
    suggested_fix = Column(Text, default="")            # debugger's fix proposal
    applied_fix = Column(Text, default="")              # what was actually changed
    fix_attempts = Column(Integer, default=0)
    status = Column(String(24), default="open")         # open|fixing|fixed|unresolved
    test_name = Column(String(256), default="")
    error_output = Column(Text, default="")             # actual error/traceback
    created_at = Column(DateTime, default=datetime.utcnow)
    resolved_at = Column(DateTime, nullable=True)
