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
    r"(create|write|build|make|generate) (a |an |the )?(file|class|function|script|app|test|calculator|api|game|tool|cli)",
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

_TASK_KEYWORDS = [
    "file", "code", "project", "run", "test", "debug", "build",
    "create", "write", "fix", "error", "bug", "script", "function",
    "implement", "refactor", "workspace", "command",
]


def _is_conversational(prompt: str) -> bool:
    """Regex-only fallback for intent routing (used when the LLM classifier is unavailable)."""
    p = prompt.strip()
    # Content-writing patterns are conversational even if they start with "Write"
    if any(r.search(p) for r in _WRITING_CONTENT_RE):
        return True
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
        self.errors_encountered: list[str] = []
        self.commands_run: list[str] = []
        self.tests_run: list[str] = []
        self.mode = "task"
        # finish_task signaling
        self._finished = False
        self._finish_summary = ""
        self._finish_status = "completed"
        # Token usage tracking
        self._tokens_in = 0
        self._tokens_out = 0

    # ── Public entry point ─────────────────────────────────────────────────────
    def run(self):
        self._update_task_status("running", started=True)

        # Classify intent BEFORE the first event so the UI knows the mode
        self.mode = self._classify_intent(self.task.prompt)

        _emit(self.task_id, "agent_started", {
            "prompt": self.task.prompt,
            "workspace": self.workspace,
            "mode": self.mode,
        })

        try:
            if self.mode == "chat":
                self._execute_conversational(self.task.prompt)
            else:
                self._execute()
        except Exception as exc:
            logger.error(f"Loop error for task {self.task_id}: {exc}", exc_info=True)
            self._update_task_status("failed", error=str(exc))
            _emit(self.task_id, "task_failed", {"error": str(exc), "mode": self.mode})
        finally:
            _cancel_flags.pop(self.task_id, None)

    # ── Intent classification (LLM with regex fallback) ──────────────────────
    def _classify_intent(self, prompt: str) -> str:
        """Return 'chat' or 'task'.
        Uses a tiny 5-token LLM call that bypasses the semaphore.
        Result is cached so a re-run never re-classifies the same prompt.
        Falls back to regex on any error.
        """
        from app.agent.llm_client import llm_client
        from app.agent.prompts import INTENT_PROMPT

        # Simple cache: store (prompt_hash → result) in class-level dict
        import hashlib
        phash = hashlib.md5(prompt[:300].encode()).hexdigest()
        cached = _INTENT_CACHE.get(phash)
        if cached:
            return cached

        try:
            result = llm_client.chat(
                messages=[{"role": "user", "content": INTENT_PROMPT + prompt[:600]}],
                tools=None,
                max_tokens=5,
                temperature=0.0,
                bypass_semaphore=True,
            )
            answer = (result.get("content") or "").strip().upper()
            if "TASK" in answer:
                intent = "task"
            elif "CHAT" in answer:
                intent = "chat"
            else:
                intent = "task" if not _is_conversational(prompt) else "chat"
        except Exception as exc:
            logger.debug(f"Intent classifier unavailable, using regex: {exc}")
            intent = "task" if not _is_conversational(prompt) else "chat"

        _INTENT_CACHE[phash] = intent
        # Keep cache bounded
        if len(_INTENT_CACHE) > 500:
            oldest = next(iter(_INTENT_CACHE))
            del _INTENT_CACHE[oldest]
        return intent

    # ── Autonomous task execution ──────────────────────────────────────────────
    def _execute(self):
        prompt = self.task.prompt

        # ── Stage 1: automatic workspace inspection (no LLM iterations spent) ─
        _emit(self.task_id, "inspecting", {"message": "Inspecting workspace…"})
        inspection = self._inspect_workspace()
        _emit(self.task_id, "workspace_inspected", {
            "project_type": inspection.get("project_type", ""),
            "languages": inspection.get("languages", []),
        })

        # ── Stage 1b: Repo-graph context injection ────────────────────────────
        try:
            from app.repo.scanner import RepoScanner
            from app.agent.compactor import inject_repo_context
            repo_summary = RepoScanner(self.workspace).build().summary_text(max_files=40)
            self.agent.messages = inject_repo_context(self.agent.messages, repo_summary)
            logger.debug("Repo context injected into agent messages")
        except Exception as exc:
            logger.debug(f"Repo context skipped: {exc}")

        # ── Stage 2: RAG context (verified against current files) ─────────────
        rag_context, rag_count = self._get_rag_context(prompt)
        if rag_count:
            _emit(self.task_id, "rag_context", {"chunks": rag_count})

        # ── Stage 3: plan (injected into the LLM's context) ────────────────────
        _emit(self.task_id, "planning", {"message": "Generating execution plan…"})
        plan = self.agent.generate_plan(prompt)
        self._save_plan(plan)
        _emit(self.task_id, "plan_generated", {"plan": plan, "mode": self.mode})
        self.agent.planner.start_first()

        # ── Stage 4: build the task message with plan + inspection + RAG ────────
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

        # ── Stage 5: the iterative tool loop ────────────────────────────────────
        final_response = ""
        while self.iteration < self.max_iterations:
            if _is_cancelled(self.task_id):
                self._update_task_status("cancelled")
                _emit(self.task_id, "task_cancelled", {
                    "message": "Task cancelled by user.",
                    "iterations": self.iteration,
                })
                return

            self.iteration += 1
            _emit(self.task_id, "iteration_started", {
                "iteration": self.iteration,
                "max": self.max_iterations,
                "plan": self.agent.planner.steps,
            })

            try:
                # Context compaction — compact before the LLM step if needed
                from app.agent.compactor import compact_messages, needs_compaction
                if needs_compaction(self.agent.messages):
                    def _llm_sum(msgs):
                        from app.agent.llm_client import llm_client
                        r = llm_client.chat(msgs, bypass_semaphore=True, max_tokens=400)
                        return r.get("content") or ""
                    cr = compact_messages(self.agent.messages, _llm_sum)
                    if cr.tokens_saved > 0:
                        self.agent.messages = cr.compacted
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
                step_result = self.agent.step(on_waiting=self._make_on_waiting())
            except (ValueError, ConnectionError) as exc:
                # If real work was already done, complete with a summary
                # instead of discarding it as a failure.
                if self.files_created or self.files_modified or self.tests_run:
                    logger.warning(
                        f"Step failed after completed work for {self.task_id}: {exc} "
                        "— completing with work summary."
                    )
                    final_response = self._build_summary()
                    break
                self._update_task_status("failed", error=str(exc))
                _emit(self.task_id, "task_failed", {"error": str(exc), "mode": self.mode})
                return

            if step_result["type"] == "text":
                final_response = step_result.get("content") or ""
                if final_response.strip():
                    _emit(self.task_id, "agent_message", {"content": final_response, "mode": self.mode})
                if step_result["finish_reason"] in ("stop", "end_turn", "length", "eos_token"):
                    break

            elif step_result["type"] == "tool_calls":
                if step_result.get("content"):
                    _emit(self.task_id, "agent_message", {"content": step_result["content"], "mode": self.mode})

                for tc in step_result["tool_calls"]:
                    if _is_cancelled(self.task_id):
                        break
                    self._handle_tool_call(tc)
                    # finish_task was called → stop everything
                    if self._finished:
                        break

                # Advance the plan after each tool batch
                self.agent.planner.advance()
                self._save_plan(self.agent.planner.steps)
                _emit(self.task_id, "plan_updated", {"plan": self.agent.planner.steps, "mode": self.mode})

                if self._finished:
                    final_response = self._finish_summary
                    self._update_task_status(self._finish_status)
                    break

        else:
            # Hit iteration limit — honest partial report
            limit_msg = (
                f"Reached the execution limit ({self.max_iterations} iterations). "
                "The task may be incomplete — here is what was accomplished so far:\n\n"
                + self._build_summary()
            )
            _emit(self.task_id, "agent_message", {"content": limit_msg, "mode": self.mode})
            final_response = limit_msg
            self._finish_status = "failed"

        if not final_response or not final_response.strip():
            final_response = self._build_summary()

        # ── Stage 6: final report ──────────────────────────────────────────────
        self._save_final(final_response)
        self._persist_assistant_message(final_response)
        self._update_task_status(self._finish_status)
        _emit(self.task_id, "task_completed", {
            "final_response": final_response,
            "mode": self.mode,
            "iterations": self.iteration,
            "files_created": self.files_created,
            "files_modified": self.files_modified,
            "files_read": self.files_read,
            "commands_run": self.commands_run,
            "tests_run": self.tests_run,
            "errors": self.errors_encountered,
            "task_status": self._finish_status,
        })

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

        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ]

        try:
            result = llm_client.chat(
                messages=messages,
                tools=None,
                max_tokens=settings.OPENAI_MAX_TOKENS,
                on_waiting=self._make_on_waiting(),
            )
        except (ValueError, ConnectionError) as exc:
            self._update_task_status("failed", error=str(exc))
            _emit(self.task_id, "task_failed", {"error": str(exc), "mode": "chat"})
            return

        content = result.get("content") or ""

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
        risk = get_tool_risk(tool_name)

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
        self._save_tool_execution(tool_name, arguments, result, risk, duration, status)
        self.agent.record_tool_result(tc_id, tool_name, result)

        _emit(self.task_id, "tool_completed", {
            "tool": tool_name,
            "status": status,
            "duration": duration,
            "result_summary": self._summarize_result(tool_name, result),
        })

        if status == "failed":
            self.errors_encountered.append(f"{tool_name}: {result.get('error', 'Unknown error')}")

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

    # ── RAG with staleness verification ───────────────────────────────────────
    def _get_rag_context(self, query: str) -> tuple[str, int]:
        """
        Retrieve semantically relevant chunks, then VERIFY each against the
        current file content: drop chunks whose file no longer exists or whose
        text no longer matches the file (stale index).
        Returns (context_string, verified_chunk_count).
        """
        try:
            if not settings.RAG_ENABLED:
                return "", 0
            if len(query.strip()) < 20:
                return "", 0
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

    def _summarize_result(self, tool_name: str, result: dict) -> str:
        if "error" in result:
            return f"Error: {result['error']}"
        if tool_name == "list_files":    return f"Listed {result.get('total_shown', 0)} files"
        if tool_name == "read_file":     return f"Read {result.get('lines', 0)} lines from {result.get('path', '')}"
        if tool_name in ("write_file", "edit_file"): return f"{result.get('action', 'done')} — {result.get('path', '')}"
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
