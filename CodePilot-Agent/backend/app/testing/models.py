"""
SQLAlchemy models for autonomous E2E test runs, case evidence, and self-healing attempts.
"""
import uuid
from datetime import datetime, timezone

from sqlalchemy import Boolean, Column, DateTime, Float, ForeignKey, Integer, JSON, String, Text
from sqlalchemy.orm import relationship

from app.database.database import Base


def _uuid() -> str:
    return str(uuid.uuid4())


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class E2ETestRun(Base):
    __tablename__ = "e2e_test_runs"

    id = Column(String(36), primary_key=True, default=_uuid)
    user_id = Column(String(36), nullable=True, index=True)
    status = Column(String(24), default="pending")  # pending|running|healing|passed|failed|blocked|stopped|cancelled
    target_url = Column(String(256), default="http://127.0.0.1:8000")
    suites = Column(JSON, default=lambda: ["backend", "api_integration", "frontend", "journeys"])
    auto_heal = Column(Boolean, default=True)
    max_heal_attempts = Column(Integer, default=2)
    heal_attempts = Column(Integer, default=0)
    journey_mode = Column(String(24), default="fast")  # fast | full

    current_phase = Column(String(64), default="queued")
    total_tests = Column(Integer, default=0)
    passed_tests = Column(Integer, default=0)
    failed_tests = Column(Integer, default=0)
    fixed_count = Column(Integer, default=0)
    blocked_count = Column(Integer, default=0)
    summary = Column(Text, default="")
    report_json = Column(JSON, default=dict)
    error = Column(Text, default="")

    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    duration_seconds = Column(Float, default=0.0)
    created_at = Column(DateTime, default=_utcnow)

    cases = relationship(
        "E2ETestCaseResult",
        back_populates="run",
        cascade="all, delete-orphan",
        order_by="E2ETestCaseResult.created_at.asc()",
    )
    heal_logs = relationship(
        "E2EHealAttempt",
        back_populates="run",
        cascade="all, delete-orphan",
        order_by="E2EHealAttempt.created_at.asc()",
    )


class E2ETestCaseResult(Base):
    __tablename__ = "e2e_test_cases"

    id = Column(String(36), primary_key=True, default=_uuid)
    run_id = Column(String(36), ForeignKey("e2e_test_runs.id", ondelete="CASCADE"), nullable=False, index=True)
    suite = Column(String(32), nullable=False)  # backend|api_integration|frontend|journeys
    name = Column(String(200), nullable=False)
    category = Column(String(64), default="functional")
    status = Column(String(24), default="passed")  # passed|failed|fixed|blocked
    severity = Column(String(24), default="info")  # critical|high|medium|low|info
    duration_ms = Column(Float, default=0.0)

    error_message = Column(Text, default="")
    stack_trace = Column(Text, default="")
    console_errors = Column(JSON, default=list)
    network_failures = Column(JSON, default=list)
    layout_issues = Column(JSON, default=list)
    evidence_json = Column(JSON, default=dict)
    screenshot_path = Column(String(300), default="")

    root_cause = Column(Text, default="")
    proposed_fix = Column(Text, default="")
    fix_applied = Column(Boolean, default=False)
    healed_files = Column(JSON, default=list)
    created_at = Column(DateTime, default=_utcnow)

    run = relationship("E2ETestRun", back_populates="cases")


class E2EHealAttempt(Base):
    __tablename__ = "e2e_heal_attempts"

    id = Column(String(36), primary_key=True, default=_uuid)
    run_id = Column(String(36), ForeignKey("e2e_test_runs.id", ondelete="CASCADE"), nullable=False, index=True)
    case_id = Column(String(36), nullable=True)
    case_name = Column(String(200), default="")
    attempt_number = Column(Integer, default=1)
    severity = Column(String(24), default="medium")
    root_cause = Column(Text, default="")
    diagnosis_json = Column(JSON, default=dict)
    files_modified = Column(JSON, default=list)
    diff_preview = Column(Text, default="")
    status = Column(String(24), default="proposed")  # proposed|applied|verified_fixed|reverted|blocked
    regression_passed = Column(Boolean, default=False)
    created_at = Column(DateTime, default=_utcnow)

    run = relationship("E2ETestRun", back_populates="heal_logs")
