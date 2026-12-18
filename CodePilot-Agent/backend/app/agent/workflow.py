"""
LangGraph-powered execution graph for CodePilot Agent.

Graph topology:
  START
    │
    ▼
  classify_intent ──("chat")────▶ conversational ──▶ END
    │             ──("factory")─▶ factory        ──▶ END
    ▼ ("task")
  inspect_workspace
    │
    ▼
  plan_task
    │
    ▼
  compact_context ◀────────────────────────────────┐
    │                                              │
    ▼                                              │
  agent_step ──(tool_calls)──▶ execute_tools ──────┼──(continue)
    │                             │                │
    │ (text_done / error /        ├──(needs_replan)┴──▶ replan
    │  cancelled)                 │
    ▼                             ▼ (finished / cancelled / max_iter)
  finalize ◀──────────────────────┘
    │
    ▼
   END
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Optional, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph

from app.agent.checkpointer import SqliteCheckpointSaver
from app.config import settings

logger = logging.getLogger("codepilot.workflow")

_CHECKPOINTER: Optional[SqliteCheckpointSaver] = None


def get_codepilot_checkpointer() -> SqliteCheckpointSaver:
    global _CHECKPOINTER
    if _CHECKPOINTER is None:
        cp_path = Path(settings.DATABASE_PATH).with_name("codepilot_checkpoints.db")
        _CHECKPOINTER = SqliteCheckpointSaver(cp_path)
    return _CHECKPOINTER


class AgentGraphState(TypedDict, total=False):
    task_id: str
    conversation_id: str
    workspace: str
    prompt: str
    mode: str                       # "chat" | "task" | "factory"
    intent_reason: str
    inspection: dict[str, Any]
    rag_context: str
    rag_count: int
    plan: list[dict[str, Any]]
    iteration: int
    max_iterations: int
    replan_count: int
    max_replans: int
    last_step_type: str             # "text" | "tool_calls" | "error"
    last_finish_reason: str
    last_content: str
    pending_tool_calls: list[dict[str, Any]]
    had_failure: bool
    last_failed_tool: str
    last_failure_output: str
    files_read: list[str]
    files_created: list[str]
    files_modified: list[str]
    files_deleted: list[str]
    files_moved: list[str]
    commands_run: list[str]
    tests_run: list[str]
    errors_encountered: list[str]
    finished: bool
    cancelled: bool
    final_response: str
    finish_status: str              # "completed" | "failed" | "cancelled"
    tokens_in: int
    tokens_out: int
    error: str


def _runner(config: RunnableConfig):
    runner = (config.get("configurable") or {}).get("runner")
    if runner is None:
        raise RuntimeError("CodePilot LangGraph requires 'runner' in config['configurable'].")
    return runner


def build_agent_workflow(checkpointer=None):
    """Compile the real LangGraph StateGraph for CodePilot Agent."""

    def classify_intent_node(state: AgentGraphState, config: RunnableConfig) -> dict:
        r = _runner(config)
        mode = r._node_classify_intent(state["prompt"])
        reason = getattr(getattr(r, "_intent_decision", None), "reason", "")
        return {"mode": mode, "intent_reason": reason}

    def route_by_intent(state: AgentGraphState) -> str:
        mode = state.get("mode", "task")
        if mode == "chat":
            return "conversational"
        if mode == "factory":
            return "factory"
        return "inspect_workspace"

    def conversational_node(state: AgentGraphState, config: RunnableConfig) -> dict:
        r = _runner(config)
        return r._node_conversational(state["prompt"])

    def factory_node(state: AgentGraphState, config: RunnableConfig) -> dict:
        r = _runner(config)
        return r._node_factory(state["prompt"])

    def inspect_workspace_node(state: AgentGraphState, config: RunnableConfig) -> dict:
        r = _runner(config)
        return r._node_inspect_and_load_context(state["prompt"])

    def plan_task_node(state: AgentGraphState, config: RunnableConfig) -> dict:
        r = _runner(config)
        return r._node_plan_task(state["prompt"], state.get("inspection") or {}, state.get("rag_context") or "")

    def compact_context_node(state: AgentGraphState, config: RunnableConfig) -> dict:
        r = _runner(config)
        return r._node_compact_and_begin_iteration()

    def agent_step_node(state: AgentGraphState, config: RunnableConfig) -> dict:
        r = _runner(config)
        if state.get("cancelled"):
            return {"cancelled": True, "finish_status": "cancelled"}
        return r._node_agent_step()

    def route_after_step(state: AgentGraphState) -> str:
        if state.get("cancelled"):
            return "finalize"
        if state.get("last_step_type") == "error":
            return "finalize"
        if state.get("last_step_type") == "tool_calls" and state.get("pending_tool_calls"):
            return "execute_tools"
        if state.get("last_finish_reason") in ("stop", "end_turn", "length", "eos_token"):
            return "finalize"
        if (state.get("iteration") or 0) >= (state.get("max_iterations") or 1):
            return "finalize"
        return "compact_context"

    def execute_tools_node(state: AgentGraphState, config: RunnableConfig) -> dict:
        r = _runner(config)
        return r._node_execute_tools(state.get("pending_tool_calls") or [])

    def route_after_tools(state: AgentGraphState) -> str:
        if state.get("cancelled") or state.get("finished"):
            return "finalize"
        if state.get("had_failure") and (state.get("replan_count") or 0) < (state.get("max_replans") or 0):
            return "replan"
        if (state.get("iteration") or 0) >= (state.get("max_iterations") or 1):
            return "finalize"
        return "compact_context"

    def replan_node(state: AgentGraphState, config: RunnableConfig) -> dict:
        r = _runner(config)
        return r._node_replan(
            prompt=state["prompt"],
            failed_tool=state.get("last_failed_tool") or "",
            failure_output=state.get("last_failure_output") or "",
            replan_count=state.get("replan_count") or 0,
        )

    def route_after_replan(state: AgentGraphState) -> str:
        if state.get("cancelled") or state.get("finished"):
            return "finalize"
        if (state.get("iteration") or 0) >= (state.get("max_iterations") or 1):
            return "finalize"
        return "compact_context"

    def finalize_node(state: AgentGraphState, config: RunnableConfig) -> dict:
        r = _runner(config)
        return r._node_finalize(state)

    graph = StateGraph(AgentGraphState)
    graph.add_node("classify_intent", classify_intent_node)
    graph.add_node("conversational", conversational_node)
    graph.add_node("factory", factory_node)
    graph.add_node("inspect_workspace", inspect_workspace_node)
    graph.add_node("plan_task", plan_task_node)
    graph.add_node("compact_context", compact_context_node)
    graph.add_node("agent_step", agent_step_node)
    graph.add_node("execute_tools", execute_tools_node)
    graph.add_node("replan", replan_node)
    graph.add_node("finalize", finalize_node)

    graph.add_edge(START, "classify_intent")
    graph.add_conditional_edges(
        "classify_intent",
        route_by_intent,
        {
            "conversational": "conversational",
            "factory": "factory",
            "inspect_workspace": "inspect_workspace",
        },
    )
    graph.add_edge("conversational", END)
    graph.add_edge("factory", END)
    graph.add_edge("inspect_workspace", "plan_task")
    graph.add_edge("plan_task", "compact_context")
    graph.add_edge("compact_context", "agent_step")
    graph.add_conditional_edges(
        "agent_step",
        route_after_step,
        {
            "execute_tools": "execute_tools",
            "compact_context": "compact_context",
            "finalize": "finalize",
        },
    )
    graph.add_conditional_edges(
        "execute_tools",
        route_after_tools,
        {
            "replan": "replan",
            "compact_context": "compact_context",
            "finalize": "finalize",
        },
    )
    graph.add_conditional_edges(
        "replan",
        route_after_replan,
        {
            "compact_context": "compact_context",
            "finalize": "finalize",
        },
    )
    graph.add_edge("finalize", END)

    cp = checkpointer if checkpointer is not None else get_codepilot_checkpointer()
    return graph.compile(checkpointer=cp)
