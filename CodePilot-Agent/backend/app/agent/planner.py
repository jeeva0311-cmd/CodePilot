"""
Task planner — asks the LLM to generate an initial step-by-step plan,
then provides helpers for updating step statuses during execution.
"""
import json
import logging
from typing import Optional

logger = logging.getLogger("codepilot.planner")


class TaskPlanner:
    def __init__(self, llm_client, workspace_path: str):
        self._llm = llm_client
        self._workspace = workspace_path
        self.steps: list[dict] = []

    def generate_plan(self, task_description: str) -> list[dict]:
        """
        Ask the LLM for a plan.  Returns a list of step dicts.
        Falls back to a minimal default plan if LLM fails.
        """
        from app.agent.prompts import PLANNING_PROMPT
        prompt = PLANNING_PROMPT.format(
            task=task_description,
            workspace=self._workspace,
        )
        try:
            result = self._llm.chat(
                messages=[{"role": "user", "content": prompt}],
                max_tokens=800,
                temperature=0.1,
                task_type="planning",
            )
            raw = result.get("content", "[]") or "[]"
            # Strip markdown code fences if present
            raw = raw.strip()
            if raw.startswith("```"):
                raw = raw.split("```")[1]
                if raw.startswith("json"):
                    raw = raw[4:]
            steps = json.loads(raw)
            if not isinstance(steps, list):
                raise ValueError("Not a list")
            self.steps = [
                {"description": s.get("description", "Step"), "status": "pending"}
                for s in steps
            ]
        except Exception as exc:
            logger.warning(f"Plan generation failed ({exc}), using default plan.")
            self.steps = [
                {"description": "Inspect project structure", "status": "pending"},
                {"description": "Analyze the task requirements", "status": "pending"},
                {"description": "Execute the task", "status": "pending"},
                {"description": "Verify results", "status": "pending"},
            ]
        return self.steps

    def mark_step(self, index: int, status: str):
        if 0 <= index < len(self.steps):
            self.steps[index]["status"] = status

    def current_step_index(self) -> int:
        for i, s in enumerate(self.steps):
            if s["status"] in ("pending", "in_progress"):
                return i
        return len(self.steps)

    def advance(self):
        """Mark the current in-progress step completed and move to next."""
        for i, s in enumerate(self.steps):
            if s["status"] == "in_progress":
                s["status"] = "completed"
                # mark next as in_progress
                if i + 1 < len(self.steps):
                    self.steps[i + 1]["status"] = "in_progress"
                return
        # If none in_progress, start the first pending one
        for s in self.steps:
            if s["status"] == "pending":
                s["status"] = "in_progress"
                return

    def start_first(self):
        if self.steps:
            self.steps[0]["status"] = "in_progress"

    def all_done(self) -> bool:
        return all(s["status"] in ("completed", "skipped", "failed") for s in self.steps)

    def replan(
        self,
        task_description: str,
        failed_tool: str = "",
        failure_output: str = "",
    ) -> list[dict]:
        """
        Dynamically revise the remaining plan after a tool error or test failure.
        Preserves completed steps, marks the active step failed, and asks the
        planning model for concrete recovery steps (with deterministic fallback).
        """
        from app.agent.prompts import REPLAN_PROMPT

        completed: list[dict] = []
        failed_step: Optional[dict] = None
        remaining: list[dict] = []

        for s in self.steps:
            st = s.get("status", "pending")
            if st == "completed":
                completed.append(dict(s))
            elif st == "in_progress" and failed_step is None:
                failed_step = {"description": s.get("description", "Active step"), "status": "failed"}
            elif st in ("pending", "in_progress"):
                remaining.append({"description": s.get("description", "Step"), "status": "pending"})

        if failed_step is None:
            failed_step = {
                "description": f"Execute {failed_tool or 'tool'}",
                "status": "failed",
            }

        completed_txt = "\n".join(f"- {s['description']}" for s in completed) or "(none)"
        remaining_txt = "\n".join(f"- {s['description']}" for s in remaining) or "(none)"
        prompt = REPLAN_PROMPT.format(
            task=task_description[:500],
            completed_steps=completed_txt,
            failed_step=f"{failed_step['description']} (tool={failed_tool or 'unknown'})",
            failure_output=(failure_output or "Unknown error")[:1200],
            remaining_steps=remaining_txt,
        )

        revised_tail: list[dict] = []
        try:
            result = self._llm.chat(
                messages=[{"role": "user", "content": prompt}],
                max_tokens=800,
                temperature=0.1,
                task_type="planning",
            )
            raw = (result.get("content") or "[]").strip()
            if raw.startswith("```"):
                raw = raw.split("```")[1]
                if raw.startswith("json"):
                    raw = raw[4:]
                raw = raw.strip()
            start = raw.find("[")
            end = raw.rfind("]")
            if start != -1 and end > start:
                raw = raw[start:end + 1]
            parsed = json.loads(raw)
            if not isinstance(parsed, list) or not parsed:
                raise ValueError("Revised plan is empty or not a list")
            for item in parsed:
                if isinstance(item, dict) and item.get("description"):
                    revised_tail.append({
                        "description": str(item["description"]),
                        "status": "pending",
                    })
            if not revised_tail:
                raise ValueError("No valid step descriptions in revised plan")
        except Exception as exc:
            logger.warning(f"Dynamic replan LLM failed ({exc}), using deterministic recovery steps.")
            revised_tail = [
                {
                    "description": f"Diagnose and fix root cause of {failed_tool or 'tool'} failure",
                    "status": "pending",
                },
                {
                    "description": "Re-run tests/verification to confirm fix",
                    "status": "pending",
                },
            ] + remaining[:3]

        revised_tail[0]["status"] = "in_progress"
        self.steps = completed + [failed_step] + revised_tail
        return self.steps

    def to_json(self) -> str:
        return json.dumps(self.steps)
