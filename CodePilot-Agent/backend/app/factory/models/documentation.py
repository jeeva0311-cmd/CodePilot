"""Documentation model — output of the Documentation Agent."""
import uuid
from datetime import datetime
from sqlalchemy import Column, String, Text, DateTime
from app.factory.db import Base


def _uuid():
    return str(uuid.uuid4())


class Documentation(Base):
    __tablename__ = "documentation"

    id = Column(String, primary_key=True, default=_uuid)
    project_id = Column(String, nullable=False, index=True)
    doc_type = Column(String(32), nullable=False)   # readme|architecture|api|testing|summary
    title = Column(String(256), default="")
    content = Column(Text, default="")               # markdown
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
