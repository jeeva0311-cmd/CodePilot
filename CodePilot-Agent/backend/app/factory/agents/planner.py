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
      "task_type": "create_source|create_tests|create_config|create_docs",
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
