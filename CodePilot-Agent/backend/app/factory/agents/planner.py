"""
Planning Agent — breaks architecture into an ordered implementation plan.
"""
import time
from app.factory.agents.base import BaseAgent, register_agent
from app.factory.models import AgentTask, ArchitectureDecision, Requirement, Project


@register_agent
class PlanningAgent(BaseAgent):
    name = "planner"
    display_name = "Planning Agent"
    icon = "🗺️"
    role = "Breaks the project into ordered implementation tasks"
    responsibilities = [
        "Create tasks and subtasks from the architecture",
        "Order tasks with dependencies",
        "Assign each task to the right agent",
    ]

    def system_prompt(self) -> str:
        return """You are the Planning Agent in an AI software factory.
Create an ordered implementation plan from the approved architecture.

You MUST respond with ONLY a valid JSON object:
{
  "tasks": [
    {
      "title": "short task title",
      "description": "exactly what to implement in this task — name the files to create/modify",
      "assigned_to": "coder",
      "task_type": "modify_source|create_source|fix_bug|refactor|create_tests|create_config|create_docs",
      "depends_on": [0-based indices of tasks that must run before this one, e.g. [0, 1]],
      "files": ["relative/file.py", "the files this task will create or modify"]
    }
  ],
  "estimated_order": "one-line description of the build order"
}

Rules:
- 5 to 10 tasks for typical projects. Keep each task small and focused.
- Task 0 (or the first 1-2 tasks) must ALWAYS be creating the core source files.
- There must be a test-creation task that depends on all source tasks.
- Use task_type "create_tests" only for the test-generation task(s).
- Every task's assigned_to is "coder" (the coding agent builds everything).
- Dependencies use 0-based task indices.
- Respond ONLY with the JSON object."""

    def execute(self, project: Project) -> dict:
        start = time.time()
        self._emit("agent_started", {"action": "plan_tasks", "message": "Creating implementation plan…"})

        arch = (
            self.db.query(ArchitectureDecision)
            .filter(ArchitectureDecision.project_id == project.id)
            .first()
        )
        reqs = (
            self.db.query(Requirement)
            .filter(Requirement.project_id == project.id, Requirement.kind == "functional")
            .all()
        )

        arch_block = ""
        if arch:
            arch_block = (
                f"Architecture style: {arch.style}\n"
                f"Tech stack: {', '.join(t.get('name','') for t in (arch.tech_stack or []))}\n"
                f"Planned structure:\n" + "\n".join(f"  {p}" for p in (arch.project_structure or []))
            )

        req_block = "\n".join(f"- [{r.code}] {r.title}" for r in reqs)
        repo_ctx = self.repo_context_block(project)

        if getattr(project, "project_mode", "new") == "import" and repo_ctx:
            prompt = (
                f"Existing repository enhancement project: {project.name} — {project.description[:400]}\n\n"
                f"{repo_ctx}\n\n"
                f"Requirements:\n{req_block}\n\n"
                f"Architecture review:\n{arch_block}\n\n"
                "Create an ordered SDLC enhancement plan referencing ACTUAL existing file paths to modify/fix/extend "
                "and any new files/tests to add while preserving working functionality."
            )
        else:
            prompt = (
                f"Project: {project.name} — {project.description[:400]}\n\n"
                f"Requirements:\n{req_block}\n\n"
                f"Architecture:\n{arch_block}\n\n"
                f"Create the ordered implementation plan."
            )

        result = self.ask_llm_json(prompt, temperature=0.2)
        data = result["data"]
        tasks_data = data.get("tasks", [])

        # Persist plan (replace previous pending tasks)
        self.db.query(AgentTask).filter(
            AgentTask.project_id == project.id, AgentTask.status.in_(["pending", "skipped"])
        ).delete(synchronize_session=False)
        self.db.commit()

        created_ids = []
        for t in tasks_data:
            # Get the workflow_id for this project
            from app.factory.models.workflow import Workflow as _WF
            wf_row = self.db.query(_WF).filter(_WF.project_id == project.id).first()
            task = AgentTask(
                project_id=project.id,
                workflow_id=wf_row.id if wf_row else None,
                agent_name=t.get("assigned_to", "coder"),
                task_type=t.get("task_type", "create_source"),
                title=t.get("title", ""),
                description=t.get("description", ""),
                assigned_to=t.get("assigned_to", "coder"),
                depends_on=t.get("depends_on", []),
                status="pending",
            )
            self.db.add(task)
            self.db.commit()
            self.db.refresh(task)
            created_ids.append(task.id)

        self.remember("decision", "task_plan", str(len(created_ids)) + " tasks planned")

        summary = f"Planned {len(created_ids)} tasks in dependency order."
        self._record_execution(
            stage="planning", action="plan",
            input_summary=f"arch + {len(reqs)} requirements",
            output_summary=summary, output=data, status="completed",
            duration=time.time() - start,
            tokens_in=result["tokens_in"], tokens_out=result["tokens_out"],
            handoff_to="coder",
        )
        self._emit("agent_completed", {"action": "plan_tasks", "message": summary})
        return {"success": True, "summary": summary, "data": data, "task_ids": created_ids}

    def replan(self, project: Project, failed_stage: str, failure_reason: str) -> dict:
        """
        Generate targeted recovery tasks after a stage or debugging failure while
        preserving already-completed tasks.
        """
        from app.factory.models import BugReport, GeneratedFile
        from app.factory.models.workflow import Workflow as _WF

        start = time.time()
        self._emit("agent_started", {
            "action": "replan",
            "message": f"Replanning recovery after {failed_stage} failure…",
        })

        completed_tasks = (
            self.db.query(AgentTask)
            .filter(AgentTask.project_id == project.id, AgentTask.status == "completed")
            .all()
        )
        open_bugs = (
            self.db.query(BugReport)
            .filter(BugReport.project_id == project.id, BugReport.status.in_(["open", "fixing", "unresolved"]))
            .all()
        )
        files = (
            self.db.query(GeneratedFile)
            .filter(GeneratedFile.project_id == project.id)
            .order_by(GeneratedFile.path.asc())
            .all()
        )

        done_block = "\n".join(f"- [DONE] {t.title}" for t in completed_tasks) or "(none)"
        bugs_block = "\n".join(
            f"- {b.test_name}: {b.title} — {(b.error_output or b.description)[:300]}"
            for b in open_bugs[:6]
        ) or "(none)"
        files_block = "\n".join(f"- {f.path} ({len(f.content or '')} chars)" for f in files[:30]) or "(none)"

        prompt = (
            f"RECOVERY REPLANNING for project '{project.name}'.\n"
            f"Failed stage: {failed_stage}\n"
            f"Failure reason:\n{failure_reason[:1500]}\n\n"
            f"Already completed tasks (DO NOT repeat these):\n{done_block}\n\n"
            f"Open bugs / test errors:\n{bugs_block}\n\n"
            f"Current files:\n{files_block}\n\n"
            "Produce 1 to 3 focused recovery tasks (`fix_bug` or `modify_source`) to resolve the root cause."
        )

        tokens_in = tokens_out = 0
        try:
            result = self.ask_llm_json(prompt, temperature=0.2)
            data = result["data"]
            tokens_in, tokens_out = result["tokens_in"], result["tokens_out"]
            recovery_tasks = data.get("tasks") or []
        except Exception:
            recovery_tasks = []
            data = {}

        if not recovery_tasks:
            recovery_tasks = [{
                "title": f"Fix {failed_stage} failure",
                "description": f"Diagnose and repair root cause in workspace files: {failure_reason[:500]}",
                "assigned_to": "coder",
                "task_type": "fix_bug",
                "depends_on": [],
            }]

        # Preserve completed tasks; replace only failed/pending/skipped tasks with recovery tasks
        self.db.query(AgentTask).filter(
            AgentTask.project_id == project.id,
            AgentTask.status.in_(["pending", "failed", "skipped"]),
        ).delete(synchronize_session=False)
        self.db.commit()

        wf_row = self.db.query(_WF).filter(_WF.project_id == project.id).first()
        created_ids: list[str] = []
        for t in recovery_tasks[:4]:
            row = AgentTask(
                project_id=project.id,
                workflow_id=wf_row.id if wf_row else None,
                agent_name=t.get("assigned_to", "coder"),
                task_type=t.get("task_type", "fix_bug"),
                title=t.get("title", "Recovery task"),
                description=t.get("description", ""),
                assigned_to=t.get("assigned_to", "coder"),
                depends_on=t.get("depends_on", []),
                status="pending",
            )
            self.db.add(row)
            self.db.commit()
            self.db.refresh(row)
            created_ids.append(row.id)

        summary = f"Replanned {len(created_ids)} recovery task(s) after {failed_stage} failure (preserved {len(completed_tasks)} completed task(s))."
        self._record_execution(
            stage="replanning", action="replan",
            input_summary=f"{failed_stage}: {failure_reason[:200]}",
            output_summary=summary, output=data, status="completed",
            duration=time.time() - start,
            tokens_in=tokens_in, tokens_out=tokens_out,
            handoff_to="coding",
        )
        self._emit("agent_completed", {"action": "replan", "message": summary, "task_count": len(created_ids)})
        return {"success": True, "summary": summary, "task_ids": created_ids}
