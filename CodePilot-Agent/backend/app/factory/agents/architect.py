"""
Architecture Agent — proposes system design with Agent Debate (alternatives).
"""
import json
from app.factory.agents.base import BaseAgent, register_agent
from app.factory.models import ArchitectureDecision, Requirement, Project


@register_agent
class ArchitectureAgent(BaseAgent):
    name = "architect"
    display_name = "Architecture Agent"
    icon = "🏗️"
    role = "Designs the system architecture and selects technologies"
    responsibilities = [
        "Propose system architecture with alternatives (debate)",
        "Select the tech stack with justifications",
        "Generate database schema, API plan, and project structure",
    ]

    def system_prompt(self) -> str:
        return """You are the Architecture Agent in an AI software factory.
Design the complete system architecture for the project described.

You MUST respond with ONLY a valid JSON object (no markdown fences, no commentary):
{
  "style": "architecture style, e.g. 'layered monolith', 'client-server'",
  "summary": "one-paragraph overview of the design",
  "tech_stack": [{"name": "...", "purpose": "...", "reason": "why this choice"}],
  "components": [{"name": "...", "responsibility": "...", "interacts_with": ["..."]}],
  "database_schema": "SQL CREATE TABLE statements if a database is used, else 'none'",
  "api_plan": [{"method": "GET|POST|...", "path": "/...", "purpose": "..."}],
  "project_structure": ["relative/file/paths.py", "one per line in a flat array"],
  "diagrams": "a Mermaid flowchart of the architecture (graph TD syntax), as a string",
  "rationale": "explanation of key architecture decisions",
  "alternatives": [
    {"name": "alternative architecture or stack", "pros": "...", "cons": "...", "verdict": "why not chosen"}
  ],
  "final_choice": "the justified final decision after considering alternatives",
  "recommended_language": "python|javascript|other",
  "entry_point": "main file that runs the application, e.g. main.py"
}

Rules:
- The project must be runnable with standard tools (python, pytest, node, npm) — no exotic dependencies.
- For Python: use standard library + at most pytest for tests. Keep it simple enough to actually run.
- Consider at least 2 alternatives in the debate and justify the final choice.
- The project_structure must include source files AND test files (tests/test_*.py).
- Respond ONLY with the JSON object."""

    def execute(self, project: Project) -> dict:
        import time
        start = time.time()
        is_import = getattr(project, "project_mode", "new") == "import"
        self._emit("agent_started", {
            "action": "design_architecture",
            "message": "Reviewing existing architecture & planning improvements…" if is_import else "Designing system architecture…",
        })

        # Gather approved requirements as input
        reqs = (
            self.db.query(Requirement)
            .filter(Requirement.project_id == project.id)
            .order_by(Requirement.order_index.asc())
            .all()
        )
        req_lines = []
        for r in reqs:
            req_lines.append(f"- [{r.code}] {r.title}: {r.description} (priority: {r.priority})")
        req_block = "\n".join(req_lines) if req_lines else "(no formal requirements — use the description)"

        memory_block = ""
        mems = self.recall(memory_types=["context"])
        if mems:
            memory_block = "\n".join(f"- {m['key']}: {m['content'][:200]}" for m in mems[-10:])

        repo_ctx = self.repo_context_block(project)
        if is_import and repo_ctx:
            prompt = (
                f"Existing repository enhancement project: {project.name}\n"
                f"Enhancement goal: {project.description}\n\n"
                f"{repo_ctx}\n\n"
                f"Requirements:\n{req_block}\n\n"
                f"Project memory:\n{memory_block or '(none)'}\n\n"
                "Review the EXISTING architecture, keep working entry points/public interfaces compatible, "
                "include the full target project_structure (existing + new/test files), and compare at least 2 enhancement approaches."
            )
        else:
            prompt = (
                f"Project idea: {project.description}\n\nProject name: {project.name}\n\n"
                f"Approved requirements:\n{req_block}\n\n"
                f"Project memory:\n{memory_block or '(none)'}\n\n"
                f"Design the complete architecture. Remember the debate — compare at least 2 alternatives."
            )

        result = self.ask_llm_json(prompt, temperature=0.3)
        data = result["data"]

        # Persist (replace previous)
        self.db.query(ArchitectureDecision).filter(ArchitectureDecision.project_id == project.id).delete()
        self.db.commit()
        arch = ArchitectureDecision(
            project_id=project.id,
            style=data.get("style", ""),
            tech_stack=data.get("tech_stack", []),
            components=data.get("components", []),
            database_schema=data.get("database_schema", ""),
            api_plan=data.get("api_plan", []),
            project_structure=data.get("project_structure", []),
            diagrams=data.get("diagrams", ""),
            rationale=data.get("rationale", ""),
            alternatives=data.get("alternatives", []),
            final_choice=data.get("final_choice", ""),
        )
        self.db.add(arch)
        self.db.commit()

        # Remember key decisions for later agents
        self.remember("decision", "architecture_style", data.get("style", ""))
        self.remember("decision", "tech_stack", json.dumps(data.get("tech_stack", [])[:8]))
        self.remember("decision", "project_structure", json.dumps(data.get("project_structure", [])))
        self.remember("decision", "entry_point", data.get("entry_point", "main.py"))
        self.remember("decision", "recommended_language", data.get("recommended_language", "python"))

        summary = (
            f"Architecture: {data.get('style', 'n/a')}. "
            f"Tech stack: {', '.join(t.get('name','') for t in data.get('tech_stack', [])[:4])}. "
            f"Debated {len(data.get('alternatives', []))} alternatives."
        )

        self._record_execution(
            stage="architecture", action="design",
            input_summary=f"{len(reqs)} requirements",
            output_summary=summary, output=data, status="completed",
            duration=time.time() - start,
            tokens_in=result["tokens_in"], tokens_out=result["tokens_out"],
            handoff_to="planner",
        )
        self._emit("agent_completed", {"action": "design_architecture", "message": summary})
        return {"success": True, "summary": summary, "data": data, "architecture_id": arch.id}
