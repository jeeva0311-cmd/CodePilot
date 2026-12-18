"""FileVersion model — immutable per-change snapshots for diff & rollback."""
import uuid
from datetime import datetime
from sqlalchemy import Column, String, Text, DateTime, Integer
from app.factory.db import Base


def _uuid():
    return str(uuid.uuid4())


class FileVersion(Base):
    __tablename__ = "file_versions"

    id = Column(String, primary_key=True, default=_uuid)
    project_id = Column(String, nullable=False, index=True)
    file_path = Column(Text, nullable=False, index=True)
    version_number = Column(Integer, nullable=False, default=1)
    action = Column(String(24), nullable=False, default="baseline")  # baseline|created|modified|deleted|rollback
    author = Column(String(48), nullable=False, default="import")    # import|coder|debugger|qa|docs|user
    content = Column(Text, default="")
    previous_content = Column(Text, default="")
    summary = Column(Text, default="")
    created_at = Column(DateTime, default=datetime.utcnow)
