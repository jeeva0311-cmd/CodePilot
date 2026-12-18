"""
Agent execution loop — runs in a background thread.

Autonomous coding-agent loop:
  1. Classify intent (LLM, regex fallback) → chat or task
  2. Chat mode: single LLM reply, no tools
  3. Task mode: auto-inspect workspace → RAG (verified against current files)
     → plan (injected into LLM context) → iterative tool loop
     → finish_task tool or text-stop → final report
"""
import json
import logging
import re
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional

from sqlalchemy.orm import Session

from app.agent.agent import CodePilotAgent
from app.config import settings
from app.models import AgentTask, TaskStep, ToolExecution, FileChange, ApprovalRequest
from app.services.event_bus import event_bus
from app.services.approval_service import approval_service
from app.security.sandbox import get_tool_risk

logger = logging.getLogger("codepilot.loop")

# In-memory cancellation flags: task_id → bool
_cancel_flags: dict[str, bool] = {}

# Intent classification cache — keyed by md5(prompt[:300])
_INTENT_CACHE: dict[str, str] = {}

# ── Regex fallback patterns for intent routing ────────────────────────────────
_CONVERSATIONAL_PATTERNS = [
    r"^\s*(hi|hello|hey|good (morning|afternoon|evening)|howdy|greetings)[!.,\s]*$",
    r"^\s*how are you[?!.,\s]*$",
    r"^\s*what (is|are|can) (you|this|codepilot)[?.,\s]",
    r"^\s*(thanks?|thank you|cheers|great|awesome|cool)[!.,\s]*$",
    r"^\s*(yes|no|ok|okay|sure|alright)[!.,\s]*$",
    r"i want to learn",
    r"explain (to me )?what",
    r"explain (to me )?how",
    r"what (is|are) [a-z]",
    r"how do(es)? [a-z]",
    r"give me an example",
    r"what's the difference between",
    r"teach me",
]
_CONV_RE = [re.compile(p, re.IGNORECASE) for p in _CONVERSATIONAL_PATTERNS]

_CODING_TASK_PATTERNS = [
    r"inspect (the |my |this )?project",
    r"(create|write|build|make|generate) (a |an |the )?(file|class|function|script|test|calculator|api|game|tool|cli)",
    r"(fix|debug|find|identify) (the |a |this )?(bug|error|issue|problem)",
    r"(read|open|show) (the |this )?(file|code|source)",
    r"run (the |my |the )?(test|command|script)",
    r"(list|show) (the |all )?(files|directory)",
    r"git (status|log|diff)",
    r"search (the |my |this )?(code|codebase|project)",
    r"refactor",
    r"add (a |an )?(feature|function|method|endpoint)",
    r"(modify|update|change) (the |this |my )?code",
]

# Factory patterns — requests to build a NEW application from scratch
_FACTORY_PATTERNS = [
    r"build (me )?(a |an )(complete|full|working|functional |new )?[\w\s]+(app|application|system|tool|platform|service|api|website|web app|cli|bot|dashboard)",
    r"create (a |an )(complete|full|working|functional |new )?[\w\s]+(application|system|platform|service)",
    r"develop (a |an )[\w\s]+(application|app|system|software|tool|service)",
    r"make (a |an )(complete|full|working|functional )?[\w\s]+(application|app|system|software)",
    r"(build|create|develop|make|write) (a |an )?(full.?stack|end.?to.?end|complete|production)",
    r"(requirements|tests?|documentation|readme).*(and|with|including).*(tests?|code|documentation|build)",
    r"i (want|need|would like) (to build|to create|to develop|to make) (a |an )?",
    r"design and (implement|build|create|develop)",
    r"(create|build|develop) a (python|javascript|typescript|react|fastapi|flask|django|node|java|go|rust) (app|application|project|system|tool|service)",
]

# Content-writing phrases that look like "write X" but are CHAT not TASK
_WRITING_CONTENT_PATTERNS = [
    r"write (a |an )?(email|letter|essay|poem|story|introduction|bio|message|report|summary|description|cover letter|linkedin|profile|bio|tweet|post)",
    r"write (a |an )?(professional|formal|informal|friendly|short|brief)",
    r"draft (a |an )",
    r"compose (a |an )",
    r"write me (a |an )?\d",  # "write me a 2-sentence"
    r"write me (a |an )?(short|brief|quick|simple)",
]
_WRITING_CONTENT_RE = [re.compile(p, re.IGNORECASE) for p in _WRITING_CONTENT_PATTERNS]
_TASK_RE = [re.compile(p, re.IGNORECASE) for p in _CODING_TASK_PATTERNS]
_FACTORY_RE = [re.compile(p, re.IGNORECASE) for p in _FACTORY_PATTERNS]

_TASK_KEYWORDS = [
    "file", "code", "project", "run", "test", "debug", "build",
    "create", "write", "fix", "error", "bug", "script", "function",
    "implement", "refactor", "workspace", "command",
]


def _is_factory(prompt: str) -> bool:
    """Return True if the prompt requests building a new application from scratch."""
    return any(r.search(prompt.strip()) for r in _FACTORY_RE)


def _is_conversational(prompt: str) -> bool:
    """Regex-only fallback for intent routing (used when the LLM classifier is unavailable)."""
    p = prompt.strip()
    if any(r.search(p) for r in _WRITING_CONTENT_RE):
        return True
    if any(r.search(p) for r in _FACTORY_RE):
        return False  # factory prompts are not conversational
    if any(r.search(p) for r in _TASK_RE):
        return False
    if any(r.search(p) for r in _CONV_RE):
        return True
    if len(p) < 80 and not any(kw in p.lower() for kw in _TASK_KEYWORDS):
        return True
    return False


def cancel_task(task_id: str):
    _cancel_flags[task_id] = True


def _is_cancelled(task_id: str) -> bool:
    return _cancel_flags.get(task_id, False)


def _emit(task_id: str, event_type: str, data: dict):
    event_bus.publish(task_id, event_type, data)


class AgentLoop:
    def __init__(self, task: AgentTask, db: Session):
        self.task = task
        self.db = db
        self.task_id = task.id
        self.workspace = task.workspace_path
        self.agent = CodePilotAgent(self.workspace)
        self.max_iterations = settings.MAX_AGENT_ITERATIONS
        self.iteration = 0
        self.files_read: list[str] = []
        self.files_created: list[str] = []
        self.files_modified: list[str] = []
        self.files_deleted: list[str] = []
        self.files_moved: list[str] = []
        self.errors_encountered: list[str] = []
        self.commands_run: list[str] = []
        self.tests_run: list[str] = []
        self.mode = "task"
        # finish_task signaling
        self._finished = False
        self._finish_summary = ""
        self._finish_status = "completed"
        # Replan tracking
        self.replan_count = 0
        self.max_replans = 3
        self._last_tool_status = "completed"
        self._last_tool_failure = ""
        # Token usage tracking
        self._tokens_in = 0
        self._tokens_out = 0

    # ── Public entry point (LangGraph StateGraph execution) ────────────────────
    def run(self):
        self._update_task_status("running", started=True)

        try:
            from app.agent.workflow import build_agent_workflow
            graph = build_agent_workflow()
            initial_state = {
                "task_id": self.task_id,
                "conversation_id": self.task.conversation_id or "",
                "workspace": self.workspace,
                "prompt": self.task.prompt,
                "iteration": 0,
                "max_iterations": self.max_iterations,
                "replan_count": 0,
                "max_replans": self.max_replans,
                "finished": False,
                "cancelled": False,
                "finish_status": "completed",
                "had_failure": False,
                "errors_encountered": [],
            }
            config = {
                "configurable": {"thread_id": self.task_id, "runner": self},
                "recursion_limit": max(50, self.max_iterations * 6 + 20),
            }
            graph.invoke(initial_state, config=config)
        except Exception as exc:
            logger.error(f"Loop error for task {self.task_id}: {exc}", exc_info=True)
            self._update_task_status("failed", error=str(exc))
            _emit(self.task_id, "task_failed", {"error": str(exc), "mode": self.mode})
        finally:
            _cancel_flags.pop(self.task_id, None)

    # ── LangGraph Node Methods ─────────────────────────────────────────────────
    def _node_classify_intent(self, prompt: str) -> str:
        self.mode = self._classify_intent(prompt)
        _emit(self.task_id, "agent_started", {
            "prompt": prompt,
            "workspace": self.workspace,
            "mode": self.mode,
        })
        return self.mode

    def _node_conversational(self, prompt: str) -> dict:
        self._execute_conversational(prompt)
        return {
            "mode": "chat",
            "iteration": self.iteration,
            "finished": True,
            "finish_status": "completed",
            "tokens_in": self._tokens_in,
            "tokens_out": self._tokens_out,
        }

    def _node_factory(self, prompt: str) -> dict:
        self._execute_factory(prompt)
        return {
            "mode": "factory",
            "iteration": self.iteration,
            "finished": True,
            "finish_status": "completed",
        }

    def _node_inspect_and_load_context(self, prompt: str) -> dict:
        _emit(self.task_id, "inspecting", {"message": "Inspecting workspace…"})
        inspection = self._inspect_workspace()
        _emit(self.task_id, "workspace_inspected", {
            "project_type": inspection.get("project_type", ""),
            "languages": inspection.get("languages", []),
        })

        try:
            from app.repo.scanner import RepoScanner
            from app.agent.compactor import inject_repo_context
            repo_summary = RepoScanner(self.workspace).build().summary_text(max_files=40)
            self.agent.messages = inject_repo_context(self.agent.messages, repo_summary)
            logger.debug("Repo context injected into agent messages")
        except Exception as exc:
            logger.debug(f"Repo context skipped: {exc}")

        prior_history = self._load_conversation_history(prompt)
        if prior_history:
            self.agent.context.load_history(prior_history)

        rag_context, rag_count = self._get_rag_context(prompt)
        if rag_count:
            _emit(self.task_id, "rag_context", {"chunks": rag_count})

        return {
            "inspection": inspection,
            "rag_context": rag_context,
            "rag_count": rag_count,
        }

    def _node_plan_task(self, prompt: str, inspection: dict, rag_context: str) -> dict:
        _emit(self.task_id, "planning", {"message": "Generating execution plan…"})
        plan = self.agent.generate_plan(prompt)
        self._save_plan(plan)
        _emit(self.task_id, "plan_generated", {"plan": plan, "mode": self.mode})
        self.agent.planner.start_first()

        task_msg = f"Workspace: {self.workspace}\n\nTask: {prompt}"
        if plan:
            plan_lines = "\n".join(
                f"{i + 1}. {s['description']}" for i, s in enumerate(plan)
            )
            task_msg += f"\n\n**Your execution plan (work through it, adapt as needed):**\n{plan_lines}"
        task_msg += f"\n\n**Workspace inspection (automatic):**\n{inspection.get('summary', '')}"
        if rag_context:
            task_msg += f"\n\n---\n**Relevant workspace context (verified against current files):**\n{rag_context}"
        task_msg += (
            "\n\nRemember: inspect files before editing, run or test your changes, "
            "and call finish_task with a full report when done."
        )
        self.agent.add_user_message(task_msg)
        return {"plan": plan}

    def _node_compact_and_begin_iteration(self) -> dict:
        if _is_cancelled(self.task_id):
            return {"cancelled": True, "finish_status": "cancelled"}

        self.iteration += 1
        self._update_task_status("running")
        _emit(self.task_id, "iteration_started", {
            "iteration": self.iteration,
            "max": self.max_iterations,
            "plan": self.agent.planner.steps,
        })

        from app.agent.compactor import compact_messages, needs_compaction
        if needs_compaction(self.agent.messages):
            def _llm_sum(msgs):
                from app.agent.llm_client import llm_client
                r = llm_client.chat(msgs, bypass_semaphore=True, max_tokens=400, task_type="compaction")
                return r.get("content") or ""
            cr = compact_messages(self.agent.messages, _llm_sum)
            if cr.summary_text:
                retained_ids = [
                    m["_db_id"]
                    for m in (cr.compacted[-cr.retained_verbatim:] if cr.retained_verbatim > 0 else [])
                    if isinstance(m, dict) and m.get("_db_id")
                ]
                self.agent.messages = cr.compacted
                self._persist_compaction_summary(cr.summary_text, retained_ids=retained_ids)
                _emit(self.task_id, "context_compacted", {
                    "messages_before": cr.original_count,
                    "messages_after": len(cr.compacted),
                    "tokens_saved": cr.tokens_saved,
                    "summary_preview": cr.summary_text[:200],
                })
                logger.info(
                    f"Context compacted: {cr.original_count}→{len(cr.compacted)} "
                    f"msgs, ~{cr.tokens_saved} tokens freed"
                )
        return {"iteration": self.iteration, "cancelled": False}

    def _node_agent_step(self) -> dict:
        if _is_cancelled(self.task_id):
            return {"cancelled": True, "finish_status": "cancelled"}

        try:
            step_result = self.agent.step(on_waiting=self._make_on_waiting())
            usage = step_result.get("usage") or {}
            self._tokens_in += int(usage.get("prompt_tokens") or 0)
            self._tokens_out += int(usage.get("completion_tokens") or 0)
        except (ValueError, ConnectionError) as exc:
            if self.files_created or self.files_modified or self.files_deleted or self.files_moved or self.tests_run:
                logger.warning(
                    f"Step failed after completed work for {self.task_id}: {exc} "
                    "— completing with work summary."
                )
                return {
                    "last_step_type": "error",
                    "final_response": self._build_summary(),
                    "finish_status": "completed",
                    "tokens_in": self._tokens_in,
                    "tokens_out": self._tokens_out,
                }
            return {
                "last_step_type": "error",
                "error": str(exc),
                "finish_status": "failed",
                "tokens_in": self._tokens_in,
                "tokens_out": self._tokens_out,
            }

        if step_result["type"] == "text":
            content = step_result.get("content") or ""
            if content.strip():
                _emit(self.task_id, "agent_message", {"content": content, "mode": self.mode})
            return {
                "last_step_type": "text",
                "last_content": content,
                "last_finish_reason": step_result.get("finish_reason", "stop"),
                "final_response": content,
                "pending_tool_calls": [],
                "tokens_in": self._tokens_in,
                "tokens_out": self._tokens_out,
            }

        if step_result.get("content"):
            _emit(self.task_id, "agent_message", {"content": step_result["content"], "mode": self.mode})
        return {
            "last_step_type": "tool_calls",
            "last_content": step_result.get("content") or "",
            "last_finish_reason": step_result.get("finish_reason", "tool_calls"),
            "pending_tool_calls": step_result.get("tool_calls") or [],
            "tokens_in": self._tokens_in,
            "tokens_out": self._tokens_out,
        }

    def _node_execute_tools(self, tool_calls: list[dict]) -> dict:
        had_failure = False
        last_failed_tool = ""
        last_failure_output = ""

        for tc in tool_calls:
            if _is_cancelled(self.task_id):
                return {"cancelled": True, "finish_status": "cancelled"}
            self._handle_tool_call(tc)
            if self._last_tool_status == "failed":
                had_failure = True
                last_failed_tool = tc.get("name", "")
                last_failure_output = self._last_tool_failure
            if self._finished:
                break

        if not had_failure:
            self.agent.planner.advance()
            self._save_plan(self.agent.planner.steps)
            _emit(self.task_id, "plan_updated", {"plan": self.agent.planner.steps, "mode": self.mode})

        update: dict = {
            "pending_tool_calls": [],
            "had_failure": had_failure,
            "last_failed_tool": last_failed_tool,
            "last_failure_output": last_failure_output,
            "plan": self.agent.planner.steps,
            "files_read": list(self.files_read),
            "files_created": list(self.files_created),
            "files_modified": list(self.files_modified),
            "files_deleted": list(self.files_deleted),
            "files_moved": list(self.files_moved),
            "commands_run": list(self.commands_run),
            "tests_run": list(self.tests_run),
            "errors_encountered": list(self.errors_encountered),
            "finished": self._finished,
        }
        if self._finished:
            update["final_response"] = self._finish_summary
            update["finish_status"] = self._finish_status
        return update

    def _node_replan(self, prompt: str, failed_tool: str, failure_output: str, replan_count: int) -> dict:
        """Dynamic replanning hook (implemented in full by TaskPlanner.replan)."""
        self.replan_count = replan_count + 1
        if hasattr(self.agent.planner, "replan"):
            revised = self.agent.planner.replan(
                task_description=prompt,
                failed_tool=failed_tool,
                failure_output=failure_output,
            )
            self._save_plan(revised)
            _emit(self.task_id, "plan_updated", {"plan": revised, "mode": self.mode, "replanned": True})
            _emit(self.task_id, "replan_triggered", {
                "attempt": self.replan_count,
                "failed_tool": failed_tool,
                "reason": failure_output[:200],
                "plan": revised,
            })
            # Inject a concise recovery directive so the LLM adjusts immediately
            remaining_desc = "\n".join(
                f"- {s['description']}" for s in revised if s.get("status") in ("pending", "in_progress")
            )
            self.agent.add_user_message(
                f"[DYNAMIC REPLAN #{self.replan_count}] Tool `{failed_tool}` reported an error:\n"
                f"{failure_output[:800]}\n\n"
                f"Updated plan:\n{remaining_desc}\n"
                "Diagnose the root cause, apply a fix, and re-verify before calling finish_task."
            )
        return {"replan_count": self.replan_count, "had_failure": False, "plan": self.agent.planner.steps}

    def _node_finalize(self, state: dict) -> dict:
        if state.get("cancelled") or _is_cancelled(self.task_id):
            self._update_task_status("cancelled")
            _emit(self.task_id, "task_cancelled", {
                "message": "Task cancelled by user.",
                "iterations": self.iteration,
            })
            return {"cancelled": True, "finish_status": "cancelled", "finished": True}

        if state.get("error") and state.get("finish_status") == "failed":
            err = state["error"]
            self._update_task_status("failed", error=err)
            _emit(self.task_id, "task_failed", {"error": err, "mode": self.mode})
            return {"finish_status": "failed", "finished": True}

        final_response = state.get("final_response") or ""
        finish_status = state.get("finish_status") or self._finish_status

        if not self._finished and self.iteration >= self.max_iterations and not final_response.strip():
            final_response = (
                f"Reached the execution limit ({self.max_iterations} iterations). "
                "The task may be incomplete — here is what was accomplished so far:\n\n"
                + self._build_summary()
            )
            _emit(self.task_id, "agent_message", {"content": final_response, "mode": self.mode})
            finish_status = "failed"
        elif not final_response.strip():
            final_response = self._build_summary()

        self._save_final(final_response)
        self._persist_assistant_message(final_response)
        self._update_task_status(finish_status)
        _emit(self.task_id, "task_completed", {
            "final_response": final_response,
            "mode": self.mode,
            "iterations": self.iteration,
            "files_created": self.files_created,
            "files_modified": self.files_modified,
            "files_deleted": self.files_deleted,
            "files_moved": self.files_moved,
            "files_read": self.files_read,
            "commands_run": self.commands_run,
            "tests_run": self.tests_run,
            "errors": self.errors_encountered,
            "task_status": finish_status,
        })
        return {"final_response": final_response, "finish_status": finish_status, "finished": True}

    def _classify_intent(self, prompt: str) -> str:
        """Return 'chat', 'task', or 'factory' via intelligent IntentRouter."""
        from app.agent.intent_router import intent_router
        decision = intent_router.classify(prompt, workspace=self.workspace)
        self._intent_decision = decision
        logger.info(
            f"Intent routed task {self.task_id}: mode={decision.mode} "
            f"(conf={decision.confidence:.2f}, source={decision.source}, reason={decision.reason})"
        )
        return decision.mode

    def _make_on_waiting(self) -> object:
        """Return a callback that emits a rate_limiting SSE event."""
        task_id = self.task_id

        def _cb(msg: str):
            _emit(task_id, "rate_limiting", {"message": msg})

        return _cb
    def _inspect_workspace(self) -> dict:
        """Run get_project_info + a shallow list_files and summarize for the LLM."""
        try:
            from app.tools.filesystem import get_project_info, list_files
            info = get_project_info(self.workspace)
            tree = list_files(self.workspace, "", 2)
            files = tree.get("total_shown", 0)

            langs = ", ".join(info.get("languages", [])[:4]) or "none detected"
            ptype = info.get("project_type", "unknown")
            entry = ", ".join(info.get("main_files", [])[:3]) or "none"
            deps = ", ".join(info.get("dependency_files", [])[:3]) or "none"

            top = "\n".join(info.get("structure_summary", [])[:20])

            summary = (
                f"Project type: {ptype}\n"
                f"Languages: {langs}\n"
                f"Entry files: {entry}\n"
                f"Dependency files: {deps}\n"
                f"Total files visible (depth 2): {files}\n"
                f"Top-level structure:\n{top or '(empty workspace)'}"
            )
            return {"summary": summary, "project_type": ptype, "languages": info.get("languages", [])}
        except Exception as exc:
            logger.debug(f"Workspace inspection failed: {exc}")
            return {"summary": "(inspection unavailable)", "project_type": "", "languages": []}

    # ── Conversational mode (no tools, no plan, no RAG) ───────────────────────
    def _execute_conversational(self, prompt: str):
        """
        Single LLM call without any tool schemas — for greetings, learning questions,
        general help requests. Much faster and always produces a text response.
        """
        logger.info(f"Chat mode for task {self.task_id}")
        self.iteration = 1

        from app.agent.llm_client import llm_client
        from app.agent.prompts import SYSTEM_PROMPT
        from app.agent.compactor import compact_messages, needs_compaction, sanitize_message

        prior_history = self._load_conversation_history(prompt)
        if prior_history and needs_compaction(prior_history):
            def _llm_sum(msgs):
                r = llm_client.chat(msgs, bypass_semaphore=True, max_tokens=400, task_type="compaction")
                return r.get("content") or ""
            cr = compact_messages(prior_history, _llm_sum)
            if cr.summary_text:
                retained_ids = [
                    m["_db_id"]
                    for m in (cr.compacted[-cr.retained_verbatim:] if cr.retained_verbatim > 0 else [])
                    if isinstance(m, dict) and m.get("_db_id")
                ]
                prior_history = cr.compacted
                self._persist_compaction_summary(cr.summary_text, retained_ids=retained_ids)

        messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        for hm in prior_history:
            messages.append(sanitize_message(hm))
        messages.append({"role": "user", "content": prompt})

        try:
            result = llm_client.chat(
                messages=messages,
                tools=None,
                max_tokens=settings.OPENAI_MAX_TOKENS,
                on_waiting=self._make_on_waiting(),
                task_type="chat",
            )
        except (ValueError, ConnectionError) as exc:
            self._update_task_status("failed", error=str(exc))
            _emit(self.task_id, "task_failed", {"error": str(exc), "mode": "chat"})
            return

        content = result.get("content") or ""
        usage = result.get("usage") or {}
        self._tokens_in += int(usage.get("prompt_tokens") or 0)
        self._tokens_out += int(usage.get("completion_tokens") or 0)

        if not content.strip():
            try:
                result2 = llm_client.chat(
                    messages=[{"role": "user", "content": prompt}],
                    tools=None,
                    max_tokens=settings.OPENAI_MAX_TOKENS,
                )
                content = result2.get("content") or ""
            except Exception:
                pass

        if not content.strip():
            content = (
                "I'm here to help! Could you give me more detail about what you'd like to do? "
                "I can complete software development tasks in your workspace (creating files, "
                "fixing bugs, running tests) or answer programming questions."
            )

        _emit(self.task_id, "agent_message", {"content": content, "mode": "chat"})
        self._save_final(content)
        self._persist_assistant_message(content)
        self._update_task_status("completed")
        _emit(self.task_id, "task_completed", {
            "final_response": content,
            "mode": "chat",
            "iterations": 1,
            "files_created": [],
            "files_modified": [],
            "files_read": [],
            "commands_run": [],
            "tests_run": [],
            "errors": [],
            "task_status": "completed",
        })

    # ── Tool call handling ─────────────────────────────────────────────────────
    def _handle_tool_call(self, tc: dict):
        tool_name = tc["name"]
        arguments = tc["arguments"]
        tc_id = tc["id"]
        risk = get_tool_risk(tool_name, arguments=arguments, workspace=self.workspace)

        _emit(self.task_id, "tool_started", {
            "tool": tool_name,
            "arguments": arguments,
            "risk": risk,
            "iteration": self.iteration,
        })

        need_approval = (
            (risk == "high" and settings.REQUIRE_APPROVAL_FOR_HIGH_RISK) or
            (risk == "medium" and settings.REQUIRE_APPROVAL_FOR_MEDIUM_RISK)
        )

        if need_approval:
            decision = self._request_approval(tool_name, arguments, risk)
            if decision != "approved":
                result = {"success": False, "error": "Operation rejected by user.", "rejected": True}
                self.agent.record_tool_result(tc_id, tool_name, result)
                _emit(self.task_id, "tool_rejected", {"tool": tool_name, "reason": "User rejected the operation."})
                self._save_tool_execution(tool_name, arguments, result, risk, 0, "rejected")
                return

        start = time.time()
        result = self.agent.execute_tool(tool_name, arguments)
        duration = round(time.time() - start, 3)

        # ── finish_task: capture the report and signal completion ──────────────
        if tool_name == "finish_task" and result.get("task_complete"):
            self._finished = True
            self._finish_summary = result.get("summary", "") or self._build_summary()
            self._finish_status = result.get("task_status", "completed")
            self.agent.record_tool_result(tc_id, tool_name, {
                "success": True, "acknowledged": True,
                "message": "Task finished. Loop stopping.",
            })
            _emit(self.task_id, "tool_completed", {
                "tool": tool_name, "status": "completed", "duration": duration,
                "result_summary": f"Task {self._finish_status}",
            })
            return

        self._track_changes(tool_name, arguments, result)
        self._track_executions(tool_name, arguments, result)

        # Emit terminal output for run_command / run_tests so the UI Output tab fills
        if tool_name in ("run_command", "run_tests") and isinstance(result, dict):
            _emit(self.task_id, "terminal_output", {
                "command": arguments.get("command", tool_name),
                "stdout": result.get("stdout", "")[:3000],
                "stderr": result.get("stderr", "")[:1500],
                "exit_code": result.get("exit_code", -1),
            })

        status = "completed" if result.get("success", True) and "error" not in result else "failed"
        failure_detail = result.get("error", "") if status == "failed" else ""
        # Treat failing tests in run_tests as a failure trigger for dynamic replanning
        if tool_name == "run_tests" and isinstance(result, dict):
            s = result.get("summary") or {}
            if (s.get("failed", 0) > 0 or s.get("errors", 0) > 0) or (
                result.get("exit_code", 0) not in (0, 5)
            ):
                status = "failed"
                failure_detail = (
                    (result.get("stdout", "") + "\n" + result.get("stderr", "")).strip()[:1200]
                    or f"Tests failed: {s}"
                )
        elif tool_name == "run_command" and isinstance(result, dict) and not result.get("success", True):
            status = "failed"
            failure_detail = (
                result.get("error")
                or (result.get("stderr", "") + "\n" + result.get("stdout", "")).strip()[:1200]
                or f"Command exited with {result.get('exit_code')}"
            )

        self._last_tool_status = status
        self._last_tool_failure = failure_detail
        self._save_tool_execution(tool_name, arguments, result, risk, duration, status)
        self.agent.record_tool_result(tc_id, tool_name, result)

        _emit(self.task_id, "tool_completed", {
            "tool": tool_name,
            "status": status,
            "duration": duration,
            "result_summary": self._summarize_result(tool_name, result),
        })

        if status == "failed":
            self.errors_encountered.append(f"{tool_name}: {failure_detail or result.get('error', 'Unknown error')}")

    # ── Approval flow ──────────────────────────────────────────────────────────
    def _request_approval(self, tool_name: str, arguments: dict, risk: str) -> str:
        summary = self._describe_operation(tool_name, arguments)
        approval_id = str(uuid.uuid4())

        req = ApprovalRequest(
            id=approval_id,
            task_id=self.task_id,
            tool_name=tool_name,
            operation_summary=summary,
            risk_level=risk,
            input_json=json.dumps(arguments, default=str),
            status="pending",
        )
        self.db.add(req)
        self.db.commit()

        approval_service.register(approval_id)
        _emit(self.task_id, "approval_requested", {
            "approval_id": approval_id,
            "tool": tool_name,
            "summary": summary,
            "risk": risk,
            "arguments": arguments,
        })

        decision = approval_service.wait(approval_id, timeout=300.0)

        if decision == "timeout":
            _emit(self.task_id, "approval_timeout", {"approval_id": approval_id})
            return "rejected"

        _emit(self.task_id, f"approval_{decision}", {"approval_id": approval_id, "tool": tool_name})
        return decision

    # ── Factory mode — auto-launch ForgeFlow pipeline ────────────────────────
    def _execute_factory(self, prompt: str):
        """
        When the user asks to build a new application, extract project details
        with an LLM call, create a ForgeFlow project, start the 7-agent pipeline,
        and return a bridging response with the project ID so the UI can open the
        Factory panel to track progress.
        """
        logger.info(f"Factory mode for task {self.task_id}")
        self.iteration = 1
        _emit(self.task_id, "agent_message", {
            "content": "🏭 **Factory mode detected** — I'll set up the multi-agent software factory to build this for you…",
            "mode": "factory",
        })

        # Step 1: Extract name + description via LLM
        from app.agent.prompts import FACTORY_EXTRACT_PROMPT
        from app.agent.llm_client import llm_client
        import json as _json

        extract_prompt = FACTORY_EXTRACT_PROMPT.format(prompt=prompt[:1000])
        project_name = ""
        project_desc = ""
        try:
            r = llm_client.chat(
                messages=[{"role": "user", "content": extract_prompt}],
                tools=None, max_tokens=400, temperature=0.1,
                on_waiting=self._make_on_waiting(),
                task_type="intent",
            )
            raw = (r.get("content") or "{}").strip()
            if raw.startswith("```"):
                raw = raw.split("```")[1]
                if raw.startswith("json"):
                    raw = raw[4:]
            extracted = _json.loads(raw.strip())
            project_name = extracted.get("name", "")[:80]
            project_desc = extracted.get("description", "")[:2000]
        except Exception as exc:
            logger.warning(f"Factory extract failed ({exc}), using defaults")

        if not project_name:
            # Fallback: use first 55 chars of prompt as name
            project_name = prompt[:55].rstrip() + ("…" if len(prompt) > 55 else "")
        if not project_desc:
            project_desc = prompt

        _emit(self.task_id, "agent_message", {
            "content": f"**Project:** {project_name}\n\nStarting the 7-agent pipeline: Requirements → Architecture → Planning → Coding → Testing → Debugging → Documentation…",
            "mode": "factory",
        })

        # Step 2: Create the ForgeFlow project and start the pipeline
        try:
            from app.factory.db import SessionLocal as FactorySession
            from app.factory.models import Project as FProject
            from app.factory.agents.orchestrator import start_workflow
            from app.factory.bridge import get_current_user as _bridge
            import uuid

            # Look up or create the factory user for this CodePilot user
            # We identify them by the task's conversation owner
            factory_user_id = None
            if self.task.conversation_id:
                from app.models import Conversation
                conv = self.db.query(Conversation).filter(Conversation.id == self.task.conversation_id).first()
                if conv and conv.user_id:
                    # Find or create factory user by looking up codepilot user email
                    from app.models.user import User as CPUser
                    cp_user = self.db.query(CPUser).filter(CPUser.id == conv.user_id).first()
                    if cp_user:
                        fdb = FactorySession()
                        try:
                            from app.factory.models.user import User as FUser
                            fu = fdb.query(FUser).filter(FUser.email == cp_user.email).first()
                            if fu is None:
                                import secrets
                                username = cp_user.username or cp_user.email.split("@")[0]
                                n = 1
                                base = username
                                while fdb.query(FUser).filter(FUser.username == username).first():
                                    username = f"{base}{n}"; n += 1
                                fu = FUser(email=cp_user.email, username=username,
                                           hashed_password=secrets.token_hex(24))
                                fdb.add(fu); fdb.commit(); fdb.refresh(fu)
                            factory_user_id = fu.id
                        finally:
                            fdb.close()

            if factory_user_id is None:
                # Fallback: create an anonymous factory user for this task
                fdb = FactorySession()
                try:
                    from app.factory.models.user import User as FUser
                    import secrets
                    anon_email = f"factory-task-{self.task_id[:8]}@codepilot.internal"
                    fu = fdb.query(FUser).filter(FUser.email == anon_email).first()
                    if fu is None:
                        fu = FUser(email=anon_email, username=f"task_{self.task_id[:8]}",
                                   hashed_password=secrets.token_hex(24))
                        fdb.add(fu); fdb.commit(); fdb.refresh(fu)
                    factory_user_id = fu.id
                finally:
                    fdb.close()

            # Create the project record in ForgeFlow DB
            fdb = FactorySession()
            try:
                from app.factory.models import Workflow as FWorkflow
                from app.factory.security import project_root as factory_project_root
                project = FProject(
                    name=project_name,
                    description=project_desc,
                    user_id=factory_user_id,
                    status="created",
                    workspace_path=str(factory_project_root("pending")),
                )
                fdb.add(project)
                fdb.commit()
                fdb.refresh(project)
                project.workspace_path = str(factory_project_root(project.id))
                wf = FWorkflow(project_id=project.id, current_stage="requirements", status="idle")
                fdb.add(wf)
                fdb.commit()
                fdb.refresh(project)
                factory_project_id = project.id
            finally:
                fdb.close()

            # Start the pipeline (runs in its own daemon thread)
            start_workflow(factory_project_id)

            final_response = (
                f"✅ **Factory pipeline launched!**\n\n"
                f"**Project:** {project_name}\n"
                f"**Project ID:** `{factory_project_id}`\n\n"
                f"The 7-agent pipeline is now running:\n"
                f"1. 📋 Requirements Agent — analysing requirements\n"
                f"2. 🏗️ Architecture Agent — designing system\n"
                f"3. 📝 Planning Agent — creating task plan\n"
                f"4. 💻 Coding Agent — generating code\n"
                f"5. 🧪 QA Agent — writing & running tests\n"
                f"6. 🔒 Security Agent — reviewing code\n"
                f"7. 📚 Documentation Agent — writing docs\n\n"
                f"**Click the 🏭 Factory button** in the sidebar to track progress, view generated files, and download the ZIP when complete."
            )
            _emit(self.task_id, "factory_launched", {
                "project_id": factory_project_id,
                "project_name": project_name,
                "message": "Open the Factory panel to track progress.",
            })

        except Exception as exc:
            logger.error(f"Factory launch failed: {exc}", exc_info=True)
            final_response = (
                f"⚠️ **Factory pipeline could not be started:** {exc}\n\n"
                f"You can open the **Factory** panel directly and create the project manually:\n"
                f"- Name: {project_name}\n"
                f"- Description: {project_desc}"
            )

        _emit(self.task_id, "agent_message", {"content": final_response, "mode": "factory"})
        self._save_final(final_response)
        self._persist_assistant_message(final_response)
        self._update_task_status("completed")
        _emit(self.task_id, "task_completed", {
            "final_response": final_response,
            "mode": "factory",
            "iterations": 1,
        })

    # ── RAG with staleness verification ───────────────────────────────────────
    def _get_rag_context(self, query: str) -> tuple[str, int]:
        try:
            from app.rag.store import rag_store
            chunks = rag_store.query(self.workspace, query, top_k=settings.RAG_TOP_K)
            if not chunks:
                return "", 0

            ws_root = Path(self.workspace)
            relevant = []
            for c in chunks:
                if c.get("score", 0) <= 0.4:
                    continue
                fpath = ws_root / c["file"]
                if not fpath.exists():
                    continue  # stale: file deleted since indexing
                try:
                    current = fpath.read_text(encoding="utf-8", errors="replace")
                    probe = c["text"][:150].strip()
                    if probe and probe not in current:
                        continue  # stale: file changed since indexing
                except Exception:
                    continue
                relevant.append(c)

            if not relevant:
                return "", 0

            lines = []
            for c in relevant:
                lines.append(f"[{c['file']}] (score={c['score']:.2f})\n{c['text'][:400]}")
            return "\n\n".join(lines), len(relevant)
        except Exception as exc:
            logger.debug(f"RAG context retrieval failed: {exc}")
            return "", 0

    # ── Misc helpers ───────────────────────────────────────────────────────────
    def _track_executions(self, tool_name: str, args: dict, result: dict):
        """Track commands and test runs for the final report."""
        if not result.get("success", True) or "error" in result:
            return
        if tool_name == "run_command":
            cmd = args.get("command", "")
            if cmd:
                self.commands_run.append(f"{cmd} (exit {result.get('exit_code', '?')})")
        elif tool_name == "run_tests":
            s = result.get("summary", {})
            self.tests_run.append(
                f"{args.get('test_path', 'all')}: {s.get('passed', 0)} passed, {s.get('failed', 0)} failed"
            )

    def _describe_operation(self, tool_name: str, args: dict) -> str:
        if tool_name == "write_file":
            return f"Create/overwrite file: {args.get('path', '?')}"
        if tool_name == "edit_file":
            return f"Edit file: {args.get('path', '?')}"
        if tool_name == "delete_file":
            return f"Delete file: {args.get('path', '?')}"
        if tool_name == "move_file":
            src = args.get("source_path") or args.get("source") or "?"
            dst = args.get("destination_path") or args.get("destination") or "?"
            ow = " (OVERWRITE)" if args.get("overwrite") else ""
            return f"Move file: {src} -> {dst}{ow}"
        if tool_name == "run_command":
            return f"Run command: {args.get('command', '?')}"
        if tool_name == "run_tests":
            return f"Run tests in: {args.get('test_path', 'workspace')}"
        return f"Execute {tool_name} with args: {json.dumps(args, default=str)[:120]}"

    def _track_changes(self, tool_name: str, args: dict, result: dict):
        if not result.get("success", True) or "error" in result:
            return
        if tool_name == "read_file":
            path = args.get("path", "")
            if path and path not in self.files_read:
                self.files_read.append(path)
        elif tool_name == "write_file":
            path = args.get("path", "")
            action = result.get("action", "created")
            self._save_file_change(path, action)
            if action == "created":
                if path not in self.files_created: self.files_created.append(path)
            else:
                if path not in self.files_modified: self.files_modified.append(path)
        elif tool_name == "edit_file":
            path = args.get("path", "")
            if path:
                self._save_file_change(path, "modified")
                if path not in self.files_modified: self.files_modified.append(path)
        elif tool_name == "delete_file":
            path = args.get("path", "")
            if path:
                self._save_file_change(path, "deleted")
                if path not in self.files_deleted: self.files_deleted.append(path)
        elif tool_name == "move_file":
            src = result.get("source_path") or args.get("source_path", "")
            dst = result.get("destination_path") or args.get("destination_path", "")
            if dst:
                entry = f"{src} -> {dst}" if src else dst
                self._save_file_change(entry, "moved")
                if entry not in self.files_moved: self.files_moved.append(entry)

    def _summarize_result(self, tool_name: str, result: dict) -> str:
        if "error" in result:
            return f"Error: {result['error']}"
        if tool_name == "list_files":    return f"Listed {result.get('total_shown', 0)} files"
        if tool_name == "read_file":     return f"Read {result.get('lines', 0)} lines from {result.get('path', '')}"
        if tool_name in ("write_file", "edit_file"): return f"{result.get('action', 'done')} — {result.get('path', '')}"
        if tool_name == "delete_file":   return f"deleted — {result.get('path', '')}"
        if tool_name == "move_file":     return f"moved — {result.get('source_path', '')} -> {result.get('destination_path', '')}"
        if tool_name == "run_command":   return f"Exit code {result.get('exit_code', '?')} in {result.get('duration_seconds', 0):.1f}s"
        if tool_name == "run_tests":
            s = result.get("summary", {}); return f"Tests: {s.get('passed',0)} passed, {s.get('failed',0)} failed"
        if tool_name == "search_files":  return f"{result.get('total_matches', 0)} matches found"
        if tool_name == "get_project_info":
            langs = ", ".join(result.get("languages", [])); return f"Languages: {langs or 'unknown'}"
        if tool_name == "git_status":    return f"Branch: {result.get('branch', '?')}"
        if tool_name == "finish_task":    return "Task finished"
        return "Done"

    def _build_summary(self) -> str:
        lines = ["## Task Summary"]
        if self.files_created:  lines.append(f"**Files created:** {', '.join(self.files_created)}")
        if self.files_modified: lines.append(f"**Files modified:** {', '.join(self.files_modified)}")
        if self.files_deleted:  lines.append(f"**Files deleted:** {', '.join(self.files_deleted)}")
        if self.files_moved:    lines.append(f"**Files moved:** {', '.join(self.files_moved)}")
        if self.files_read:     lines.append(f"**Files read:** {', '.join(self.files_read[:10])}")
        if self.commands_run:   lines.append(f"**Commands executed:** {len(self.commands_run)}")
        if self.tests_run:     lines.append(f"**Test runs:** {'; '.join(self.tests_run)}")
        if self.errors_encountered: lines.append(f"**Errors encountered:** {len(self.errors_encountered)}")
        lines.append(f"**Iterations used:** {self.iteration}/{self.max_iterations}")
        return "\n".join(lines)

    # ── DB persistence ─────────────────────────────────────────────────────────
    def _update_task_status(self, status: str, started: bool = False, error: str = ""):
        task = self.db.query(AgentTask).filter(AgentTask.id == self.task_id).first()
        if task:
            task.status = status
            task.iterations = self.iteration
            if started: task.started_at = datetime.utcnow()
            if status in ("completed", "failed", "cancelled"):
                task.completed_at = datetime.utcnow()
                if task.started_at:
                    task.duration_seconds = (task.completed_at - task.started_at).total_seconds()
            if error: task.error_message = error
            # Persist cumulative token usage if available
            if hasattr(self, '_tokens_in') and self._tokens_in:
                task.tokens_in  = self._tokens_in
                task.tokens_out = self._tokens_out
            self.db.commit()

    def _save_plan(self, plan: list):
        task = self.db.query(AgentTask).filter(AgentTask.id == self.task_id).first()
        if task:
            task.plan_json = json.dumps(plan)
            self.db.commit()

    def _save_final(self, response: str):
        task = self.db.query(AgentTask).filter(AgentTask.id == self.task_id).first()
        if task:
            task.final_response = response
            task.iterations = self.iteration
            self.db.commit()

    def _save_tool_execution(self, tool_name, args, result, risk, duration, status):
        te = ToolExecution(
            task_id=self.task_id,
            tool_name=tool_name,
            input_json=json.dumps(args, default=str),
            output_json=json.dumps(result, default=str)[:4000],
            status=status,
            risk_level=risk,
            completed_at=datetime.utcnow(),
            duration_seconds=duration,
            error_message=result.get("error", ""),
        )
        self.db.add(te)
        self.db.commit()

    def _save_file_change(self, path: str, change_type: str):
        fc = FileChange(task_id=self.task_id, file_path=path, change_type=change_type)
        self.db.add(fc)
        self.db.commit()

    def _load_conversation_history(self, current_prompt: str) -> list[dict]:
        """Load prior messages (starting from the latest compaction_summary + its retained window)."""
        if not self.task.conversation_id:
            return []
        try:
            from app.models.conversation import Message
            from app.agent.compactor import extract_active_history_rows
            rows = (
                self.db.query(Message)
                .filter(Message.conversation_id == self.task.conversation_id)
                .order_by(Message.created_at.asc())
                .all()
            )
            if not rows:
                return []
            # Exclude the current user prompt already persisted by create_task
            if rows[-1].role == "user" and (rows[-1].content or "").strip() == current_prompt.strip():
                rows = rows[:-1]
            if not rows:
                return []

            active_rows = extract_active_history_rows(rows)
            history: list[dict] = []
            for m in active_rows:
                if not (m.content or "").strip():
                    continue
                if m.message_type == "compaction_summary" or (
                    m.role == "system" and "[CONTEXT SUMMARY" in (m.content or "")
                ):
                    history.append({
                        "role": "system",
                        "content": m.content,
                        "_compacted": True,
                        "_db_id": m.id,
                    })
                elif m.role in ("user", "assistant"):
                    history.append({"role": m.role, "content": m.content, "_db_id": m.id})
            return history
        except Exception as exc:
            logger.debug(f"Failed to load conversation history: {exc}")
            return []

    def _persist_compaction_summary(self, summary_text: str, retained_ids: Optional[list[str]] = None):
        """Save a compaction summary message to the conversation in DB."""
        if not summary_text or not self.task.conversation_id:
            return
        try:
            from app.models.conversation import Message
            meta = json.dumps({
                "retained_count": len(retained_ids or []),
                "retained_ids": retained_ids or [],
            })
            msg = Message(
                conversation_id=self.task.conversation_id,
                role="system",
                content=(
                    "[CONTEXT SUMMARY — earlier conversation compacted]\n\n"
                    + summary_text
                    + "\n\n[End of summary. Continuing conversation below.]"
                ),
                message_type="compaction_summary",
                metadata_json=meta,
            )
            self.db.add(msg)
            self.db.commit()
        except Exception as exc:
            logger.debug(f"Failed to persist compaction summary: {exc}")

    def _persist_assistant_message(self, content: str):
        """Save the assistant's final response to the conversation's message history."""
        if not content or not self.task.conversation_id:
            return
        try:
            from app.models.conversation import Message
            msg = Message(
                conversation_id=self.task.conversation_id,
                role="assistant",
                content=content,
                message_type="text",
            )
            self.db.add(msg)
            self.db.commit()
        except Exception as exc:
            logger.debug(f"Failed to persist assistant message: {exc}")
