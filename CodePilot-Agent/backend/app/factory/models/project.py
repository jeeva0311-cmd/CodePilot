"""Project model — the root entity for a software factory run."""
import uuid
from datetime import datetime
from sqlalchemy import Column, String, Text, DateTime, Integer, Float, JSON, Boolean
from app.factory.db import Base


def _uuid():
    return str(uuid.uuid4())


class Project(Base):
    __tablename__ = "projects"

    id = Column(String, primary_key=True, default=_uuid)
    user_id = Column(String, nullable=False, index=True)
    name = Column(String(256), nullable=False)
    description = Column(Text, default="")          # the user's original idea/prompt or enhancement goal
    project_mode = Column(String(32), default="new")  # new | import
    source_type = Column(String(32), default="")    # "" | local_folder | zip_upload
    source_path = Column(Text, default="")          # original local folder path or uploaded ZIP filename
    require_approval = Column(Boolean, default=False)  # require human approval for destructive existing-file changes
    status = Column(String(32), default="created")  # created|analyzing|awaiting_approval|running|completed|failed|cancelled
    workspace_path = Column(Text, default="")        # per-project isolated folder
    quality_score = Column(Float, nullable=True)
    quality_breakdown = Column(JSON, default=dict)   # transparent score components
    blueprint = Column(JSON, default=dict)           # AI Project Blueprint (dict)
    repo_analysis = Column(JSON, default=dict)       # Scanned & analyzed existing repository insights
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    completed_at = Column(DateTime, nullable=True)
