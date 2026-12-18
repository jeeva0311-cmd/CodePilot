"""
Agent base class + shared execution recording.
"""
import logging
import time
from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Session

from app.factory.db import SessionLocal
from app.factory.models import AgentExecution, ProjectMemory
from app.factory.services.event_bus import event_bus
from app.factory.agents.llm_client import llm_client
from app.agent.model_router import AGENT_TASK_TYPE_MAP

logger = logging.getLogger("forgeflow.agents")


class BaseAgent:
    """A specialized SDLC agent with role-specific instructions."""

    name: str = "base"
    display_name: str = "Base Agent"
    icon: str = "🤖"
    role: str = ""
    responsibilities: list = []
    task_type: Optional[str] = None

    def __init__(self, project_id: str, db: Optional[Session] = None):
        self.project_id = project_id
        self._db = db

    @property
    def db(self) -> Session:
        if self._db is None:
            self._db = SessionLocal()
        return self._db

    def system_prompt(self) -> str:
        raise NotImplementedError

    def remember(self, memory_type: str, key: str, content: str):
        """Write to project memory so later agents keep context."""
        mem = ProjectMemory(
            project_id=self.project_id,
            memory_type=memory_type,
            key=key,
            content=content,
            created_by=self.name,
        )
        self.db.add(mem)
        self.db.commit()

    def recall(self, memory_types: Optional[list] = None, limit: int = 40) -> list[dict]:
        """Read project memory."""
        from app.factory.models import ProjectMemory as PM
        q = self.db.query(PM).filter(PM.project_id == self.project_id)
        if memory_types:
            q = q.filter(PM.memory_type.in_(memory_types))
        rows = q.order_by(PM.created_at.desc()).limit(limit).all()
        return [{"type": r.memory_type, "key": r.key, "content": r.content} for r in reversed(rows)]

    def _record_execution(
        self, stage: str, action: str, input_summary: str,
        output_summary: str, output: dict, status: str,
        duration: float, tokens_in: int, tokens_out: int,
        handoff_to: str = "", error: str = "",
    ):
        """Persist an AgentExecution row (powers timeline + replay)."""
        exec_row = AgentExecution(
            project_id=self.project_id,
            stage=stage,
            agent_name=self.name,
            action=action,
            input_summary=input_summary[:500],
            output_summary=output_summary[:500],
            output=output,
            status=status,
            handoff_to=handoff_to,
            duration_seconds=round(duration, 3),
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            error=error,
        )
        self.db.add(exec_row)
        self.db.commit()

    def _emit(self, event_type: str, data: dict):
        event_bus.publish(self.project_id, event_type, {"agent": self.name, **data})

    def _resolved_task_type(self) -> str:
        return self.task_type or AGENT_TASK_TYPE_MAP.get(self.name, "coding")

    @staticmethod
    def repo_context_block(project) -> str:
        """Format existing repository scan & analysis context when enhancing an imported codebase."""
        if getattr(project, "project_mode", "new") != "import":
            return ""
        ra = getattr(project, "repo_analysis", None) or {}
        if not ra:
            return ""
        import json as _json
        scan = ra.get("scan") or {}
        parts = [
            "=== EXISTING REPOSITORY CONTEXT (ENHANCEMENT MODE) ===",
            f"Source: {getattr(project, 'source_type', '')} ({getattr(project, 'source_path', '')})",
            f"Primary language: {scan.get('primary_language', 'unknown')} · Files: {scan.get('file_count', 0)}",
            f"Entry points: {', '.join(scan.get('entry_points') or []) or 'none detected'}",
            f"Existing test files: {', '.join(scan.get('test_files') or []) or 'none detected'}",
        ]
        if ra.get("summary"):
            parts.append(f"Current codebase summary: {ra['summary']}")
        if ra.get("missing_features"):
            parts.append("Missing features: " + _json.dumps(ra["missing_features"][:10]))
        if ra.get("bugs_detected"):
            parts.append("Bugs detected: " + _json.dumps(ra["bugs_detected"][:10]))
        if ra.get("technical_debt"):
            parts.append("Technical debt: " + _json.dumps(ra["technical_debt"][:10]))
        if ra.get("risk_areas"):
            parts.append("High-impact / risk areas to preserve: " + _json.dumps(ra["risk_areas"][:10]))
        if scan.get("graph_summary"):
            parts.append("Repository structure & imports:\n" + str(scan["graph_summary"])[:2500])
        parts.append("=== END EXISTING REPOSITORY CONTEXT ===")
        return "\n".join(parts)

    def ask_llm_json(self, user_prompt: str, temperature: float = 0.3, max_tokens: int = None) -> dict:
        """Standard JSON-mode call with this agent's system prompt."""
        messages = [
            {"role": "system", "content": self.system_prompt()},
            {"role": "user", "content": user_prompt},
        ]
        result, tin, tout = llm_client.chat_json(
            messages, temperature=temperature, max_tokens=max_tokens,
            task_type=self._resolved_task_type(),
        )
        return {"data": result, "tokens_in": tin, "tokens_out": tout}

    def ask_llm_text(self, user_prompt: str, temperature: float = 0.3, max_tokens: int = None) -> str:
        """Standard text-mode call."""
        messages = [
            {"role": "system", "content": self.system_prompt()},
            {"role": "user", "content": user_prompt},
        ]
        result = llm_client.chat(
            messages, temperature=temperature, max_tokens=max_tokens,
            task_type=self._resolved_task_type(),
        )
        return result.get("content") or ""

    def execute(self, **kwargs) -> dict:
        """Subclasses override. Must return a dict with 'success' and 'summary'."""
        raise NotImplementedError


AGENT_REGISTRY: dict[str, type] = {}


def register_agent(cls):
    """Class decorator — add agent to the registry by name."""
    AGENT_REGISTRY[cls.name] = cls
    return cls
