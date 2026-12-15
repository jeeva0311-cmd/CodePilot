"""
LangGraph-style workflow graph for ForgeFlow AI.

Each SDLC stage is a **node**.  Directed edges control the execution sequence.
Conditional edges allow the QA stage to route to Debugging (on failure) or to
Security (on success), and the Debugging stage to route back to Coding (up to
MAX_DEBUG_RETRIES times) or forward to Security after exhausting retries.

This module does NOT require the langraph package.  It implements the same
graph-traversal semantics using plain Python + a shared state dict, keeping
the dependency footprint zero.

If you install langraph later (pip install langgraph), the node functions
defined here can be used directly as LangGraph nodes.

Architecture
-----------
  START
    │
    ▼
  requirements  (ProductAnalystAgent)
    │
    ▼
  architecture  (ArchitectureAgent)
    │
    ▼
  planning      (PlanningAgent)
    │
    ▼
  coding        (CodingAgent)
    │
    ▼
  testing       (QA_Agent) ──── FAIL ──→  debugging ──── RETRIES_EXCEEDED ──→ security
    │  PASS                                   │ FIXED
    ▼                                         └──────────────────────────────→ coding (retry)
  security      (SecurityAgent)
    │
    ▼
  documentation (DocumentationAgent)
    │
    ▼
  END
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Optional

logger = logging.getLogger("forgeflow.graph")

MAX_DEBUG_RETRIES: int = 3  # max times we route back to coding after QA failure


# ── Graph state (shared between all nodes) ────────────────────────────────────

@dataclass
class WorkflowState:
    """Mutable state shared across all agent nodes in the pipeline."""
    project: Any = None           # SQLAlchemy Project model instance
    requirements: list = field(default_factory=list)
    architecture: Any = None
    plan: list = field(default_factory=list)
    generated_files: list = field(default_factory=list)
    test_results: Any = None
    bug_reports: list = field(default_factory=list)
    security_report: Any = None
    documentation: Any = None
    debug_attempts: int = 0
    errors: list[str] = field(default_factory=list)
    current_node: str = "requirements"
    completed_nodes: list[str] = field(default_factory=list)
    quality_score: float = 0.0
    finished: bool = False
    cancelled: bool = False


# ── Node type ─────────────────────────────────────────────────────────────────

class NodeResult(Enum):
    SUCCESS = "success"
    FAILURE = "failure"
    PARTIAL = "partial"   # some tests pass — continue


# ── Graph edges ───────────────────────────────────────────────────────────────

# Unconditional edges: stage → next stage
_LINEAR_EDGES: dict[str, str] = {
    "requirements": "architecture",
    "architecture": "planning",
    "planning": "coding",
    "security": "documentation",
    "documentation": "__end__",
}

# Conditional edge from testing
def _testing_edge(state: WorkflowState) -> str:
    if state.test_results is None:
        return "security"   # no tests generated → skip debug
    all_passed = all(
        t.get("status") == "passed"
        for t in (state.test_results if isinstance(state.test_results, list) else [])
    )
    if all_passed:
        return "security"
    return "debugging"


# Conditional edge from debugging
def _debugging_edge(state: WorkflowState) -> str:
    if state.debug_attempts >= MAX_DEBUG_RETRIES:
        logger.warning("Max debug retries reached — forwarding to security anyway")
        return "security"
    return "coding"   # loop back to let coder fix the bugs


_CONDITIONAL_EDGES: dict[str, Callable[[WorkflowState], str]] = {
    "testing": _testing_edge,
    "debugging": _debugging_edge,
}


# ── Workflow graph executor ────────────────────────────────────────────────────

class WorkflowGraph:
    """
    Thin graph executor — traverses nodes using the edge map above.

    Each node function signature: (state: WorkflowState, project) → NodeResult
    """

    def __init__(self, node_map: dict[str, Callable[[WorkflowState, Any], NodeResult]]):
        self._nodes = node_map

    def run(
        self,
        project: Any,
        on_stage_change: Optional[Callable[[str], None]] = None,
        is_cancelled: Optional[Callable[[], bool]] = None,
    ) -> WorkflowState:
        state = WorkflowState(project=project)
        current = "requirements"

        while current != "__end__":
            if is_cancelled and is_cancelled():
                state.cancelled = True
                logger.info("Workflow cancelled at stage: %s", current)
                break

            state.current_node = current
            if on_stage_change:
                on_stage_change(current)

            node_fn = self._nodes.get(current)
            if node_fn is None:
                logger.error("No node function registered for stage: %s", current)
                state.errors.append(f"Missing node: {current}")
                break

            logger.info("Executing node: %s", current)
            try:
                result = node_fn(state, project)
            except Exception as exc:
                logger.error("Node %s raised: %s", current, exc, exc_info=True)
                state.errors.append(f"{current}: {exc}")
                result = NodeResult.FAILURE

            state.completed_nodes.append(current)

            # Route to next node
            if current in _CONDITIONAL_EDGES:
                current = _CONDITIONAL_EDGES[current](state)
            elif current in _LINEAR_EDGES:
                current = _LINEAR_EDGES[current]
            else:
                logger.warning("No edge from node '%s' — stopping.", current)
                break

        state.finished = True
        return state


# ── Build the ForgeFlow graph ─────────────────────────────────────────────────

def build_forgeflow_graph(db_session) -> WorkflowGraph:
    """
    Instantiate all agents and wire them into a WorkflowGraph.

    db_session should be a ForgeFlow SessionLocal() instance (from factory.db).
    """
    from app.factory.agents import (
        ProductAnalystAgent, ArchitectureAgent, PlanningAgent,
        CodingAgent, QA_Agent, DebuggingAgent, SecurityAgent, DocumentationAgent,
    )

    analyst   = ProductAnalystAgent(db_session)
    architect = ArchitectureAgent(db_session)
    planner   = PlanningAgent(db_session)
    coder     = CodingAgent(db_session)
    qa        = QA_Agent(db_session)
    debugger  = DebuggingAgent(db_session)
    security  = SecurityAgent(db_session)
    docs      = DocumentationAgent(db_session)

    def _requirements(state: WorkflowState, project) -> NodeResult:
        result = analyst.execute(project)
        state.requirements = result.get("requirements", [])
        return NodeResult.SUCCESS if state.requirements else NodeResult.PARTIAL

    def _architecture(state: WorkflowState, project) -> NodeResult:
        result = architect.execute(project)
        state.architecture = result
        return NodeResult.SUCCESS if result else NodeResult.PARTIAL

    def _planning(state: WorkflowState, project) -> NodeResult:
        result = planner.execute(project)
        state.plan = result.get("tasks", [])
        return NodeResult.SUCCESS

    def _coding(state: WorkflowState, project) -> NodeResult:
        result = coder.execute(project)
        state.generated_files = result.get("files", [])
        return NodeResult.SUCCESS if state.generated_files else NodeResult.PARTIAL

    def _testing(state: WorkflowState, project) -> NodeResult:
        result = qa.execute(project)
        state.test_results = result.get("tests", [])
        failed = [t for t in state.test_results if t.get("status") == "failed"]
        return NodeResult.SUCCESS if not failed else NodeResult.FAILURE

    def _debugging(state: WorkflowState, project) -> NodeResult:
        state.debug_attempts += 1
        result = debugger.execute(project)
        bugs = result.get("bugs", [])
        state.bug_reports.extend(bugs)
        fixed = [b for b in bugs if b.get("status") == "fixed"]
        return NodeResult.SUCCESS if fixed else NodeResult.FAILURE

    def _security(state: WorkflowState, project) -> NodeResult:
        result = security.execute(project)
        state.security_report = result
        return NodeResult.SUCCESS

    def _documentation(state: WorkflowState, project) -> NodeResult:
        result = docs.execute(project)
        state.documentation = result
        return NodeResult.SUCCESS

    return WorkflowGraph({
        "requirements":  _requirements,
        "architecture":  _architecture,
        "planning":      _planning,
        "coding":        _coding,
        "testing":       _testing,
        "debugging":     _debugging,
        "security":      _security,
        "documentation": _documentation,
    })
