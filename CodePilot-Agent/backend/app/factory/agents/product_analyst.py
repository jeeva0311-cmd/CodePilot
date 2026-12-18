"""
Product Analyst Agent — turns a raw software idea into structured requirements.
"""
import json
from app.factory.agents.base import BaseAgent, register_agent
from app.factory.models import Requirement, Project


@register_agent
class ProductAnalystAgent(BaseAgent):
    name = "product_analyst"
    display_name = "Product Analyst"
    icon = "📋"
    role = "Understands user requirements and produces structured software requirements"
    responsibilities = [
        "Identify functional and non-functional requirements",
        "Detect missing requirements and ambiguities",
        "Generate user stories and acceptance criteria",
    ]

    def system_prompt(self) -> str:
        return """You are the Product Analyst in an AI software factory.
Your job is to convert a user's software idea into clear, structured requirements.

You MUST respond with ONLY a valid JSON object (no markdown, no explanation) with this exact structure:
{
  "project_type": "string — e.g. web app, CLI tool, API, library",
  "summary": "string — one-paragraph understanding of what the user wants",
  "functional_requirements": [
    {"code": "FR-1", "title": "...", "description": "...", "user_story": "As a <role>, I want <feature> so that <benefit>", "acceptance_criteria": ["...", "..."], "priority": "must|should|could"}
  ],
  "non_functional_requirements": [
    {"code": "NFR-1", "title": "...", "description": "...", "priority": "must|should|could"}
  ],
  "ambiguities": ["string — each ambiguity or missing detail detected, or empty list if none"],
  "assumptions": ["string — assumptions made, or empty list"],
  "tech_suggestions": ["string — high-level technology suggestions relevant to the idea"]
}

Rules:
- Produce 4-8 functional requirements for small ideas, 8-15 for complex ones.
- Every functional requirement needs at least 2 acceptance criteria.
- Be specific and testable — vague requirements are failures.
- Do NOT invent features the user did not ask for.
- Respond ONLY with the JSON object."""

    def execute(self, project: Project) -> dict:
        start = self._now()
        is_import = getattr(project, "project_mode", "new") == "import"
        self._emit("agent_started", {
            "action": "analyze_requirements",
            "message": "Deriving enhancement requirements from repository analysis…" if is_import else "Analyzing your software idea…",
        })

        repo_ctx = self.repo_context_block(project)
        if is_import and repo_ctx:
            prompt = (
                f"You are analyzing an EXISTING repository to enhance/fix/extend it (NOT a greenfield rewrite).\n\n"
                f"Project name: {project.name}\n"
                f"Enhancement goal: {project.description}\n\n"
                f"{repo_ctx}\n\n"
                "Produce structured functional & non-functional requirements that preserve working functionality, "
                "fix identified bugs, address technical debt, and implement the requested/missing features."
            )
        else:
            prompt = f"User's software idea:\n\n{project.description}\n\nProject name: {project.name}\n\nAnalyze this and produce the structured requirements JSON."
        result = self.ask_llm_json(prompt, temperature=0.2)
        data = result["data"]

        # Wipe any previous requirements for a re-run
        self.db.query(Requirement).filter(Requirement.project_id == project.id).delete()
        self.db.commit()

        # Persist requirements
        order = 0
        for fr in data.get("functional_requirements", []):
            order += 1
            self.db.add(Requirement(
                project_id=project.id,
                kind="functional",
                code=fr.get("code", f"FR-{order}"),
                title=fr.get("title", ""),
                description=fr.get("description", ""),
                user_story=fr.get("user_story", ""),
                acceptance_criteria=fr.get("acceptance_criteria", []),
                priority=fr.get("priority", "must"),
                order_index=order,
            ))
        for nfr in data.get("non_functional_requirements", []):
            order += 1
            self.db.add(Requirement(
                project_id=project.id,
                kind="non_functional",
                code=nfr.get("code", f"NFR-{order}"),
                title=nfr.get("title", ""),
                description=nfr.get("description", ""),
                priority=nfr.get("priority", "must"),
                order_index=order,
            ))
        self.db.commit()

        # Remember decisions
        self.remember("context", "project_summary", data.get("summary", ""))
        self.remember("context", "project_type", data.get("project_type", ""))
        self.remember("context", "assumptions", json.dumps(data.get("assumptions", [])))

        summary = (
            f"Identified {len(data.get('functional_requirements', []))} functional and "
            f"{len(data.get('non_functional_requirements', []))} non-functional requirements. "
            f"Ambiguities: {len(data.get('ambiguities', []))}."
        )

        self._record_execution(
            stage="requirements", action="analyze",
            input_summary=project.description[:300],
            output_summary=summary, output=data, status="completed",
            duration=self._elapsed(start),
            tokens_in=result["tokens_in"], tokens_out=result["tokens_out"],
            handoff_to="user",
        )
        self._emit("agent_completed", {"action": "analyze_requirements", "message": summary})
        return {"success": True, "summary": summary, "data": data}

    @staticmethod
    def _now():
        import time
        return time.time()

    @staticmethod
    def _elapsed(start):
        import time
        return time.time() - start
