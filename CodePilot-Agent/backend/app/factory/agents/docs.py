"""
Documentation Agent — generates README, architecture docs, API docs, test report.
All files are written to the workspace AND stored in the DB.
"""
import time
from datetime import datetime
from app.factory.agents.base import BaseAgent, register_agent
from app.factory.models import (
    Project, Requirement, ArchitectureDecision, GeneratedFile,
    TestCase, BugReport, Documentation,
)
from app.factory.security import project_root, validate_path
from app.factory.agents.llm_client import llm_client


@register_agent
class DocumentationAgent(BaseAgent):
    name = "docs"
    display_name = "Documentation Agent"
    icon = "📚"
    role = "Generates all project documentation"
    responsibilities = [
        "Write README with installation and usage",
        "Document architecture, API, and testing",
        "Produce a final project summary",
    ]

    def system_prompt(self) -> str:
        return """You are the Documentation Agent in an AI software factory.
Write professional, accurate documentation for the generated project.

You MUST respond with ONLY a valid JSON object:
{
  "readme": "complete README.md content in markdown",
  "architecture_doc": "architecture documentation in markdown",
  "api_doc": "API documentation in markdown (or 'No API endpoints' if none)",
  "test_report": "testing documentation in markdown, summarizing what is tested and results",
  "summary": "a final project summary in markdown"
}

Rules:
- The README must include: what the project is, features, installation steps, how to run, how to test.
- Installation steps must match the ACTUAL files and entry point generated.
- Use markdown formatting with headers, lists, and code fences.
- Be factual — only document what actually exists.
- Respond ONLY with the JSON object."""

    def execute(self, project: Project) -> dict:
        start = time.time()
        self._emit("agent_started", {"action": "generate_docs", "message": "Generating documentation…"})

        # Gather all artifacts for accurate documentation
        reqs = self.db.query(Requirement).filter(Requirement.project_id == project.id).all()
        arch = self.db.query(ArchitectureDecision).filter(ArchitectureDecision.project_id == project.id).first()
        files = self.db.query(GeneratedFile).filter(GeneratedFile.project_id == project.id).all()
        tests = self.db.query(TestCase).filter(TestCase.project_id == project.id).all()
        bugs = self.db.query(BugReport).filter(BugReport.project_id == project.id).all()

        file_list = "\n".join(f"- {f.path} ({f.language})" for f in files) or "(none)"
        test_list = "\n".join(f"- {t.name}: {t.status}" for t in tests) or "(none)"
        req_list = "\n".join(f"- [{r.code}] {r.title} ({r.approved})" for r in reqs) or "(none)"
        arch_block = f"Style: {arch.style}\nStack: {', '.join(t.get('name','') for t in (arch.tech_stack or []))}" if arch else "(none)"
        bug_list = "\n".join(f"- {b.title}: {b.status}" for b in bugs) or "(none)"

        prompt = (
            f"Project: {project.name}\nIdea: {project.description[:400]}\n\n"
            f"Requirements:\n{req_list}\n\n"
            f"Architecture:\n{arch_block}\n\n"
            f"Generated files:\n{file_list}\n\n"
            f"Test results:\n{test_list}\n\n"
            f"Bugs and fixes:\n{bug_list}\n\n"
            f"Write the complete documentation set. Use the real file names and entry point."
        )

        result = self.ask_llm_json(prompt, temperature=0.3)
        data = result["data"]

        # Persist to DB
        self.db.query(Documentation).filter(Documentation.project_id == project.id).delete()
        doc_map = {
            "readme": data.get("readme", ""),
            "architecture": data.get("architecture_doc", ""),
            "api": data.get("api_doc", ""),
            "testing": data.get("test_report", ""),
            "summary": data.get("summary", ""),
        }
        titles = {
            "readme": "README",
            "architecture": "Architecture",
            "api": "API Documentation",
            "testing": "Test Report",
            "summary": "Project Summary",
        }
        for doc_type, content in doc_map.items():
            if content:
                self.db.add(Documentation(
                    project_id=project.id,
                    doc_type=doc_type,
                    title=titles.get(doc_type, doc_type),
                    content=content,
                ))
        self.db.commit()

        # Also write README.md into the real workspace (so the ZIP has it)
        ws = project_root(project.id)
        if doc_map["readme"]:
            readme_path = ws / "README.md"
            readme_path.write_text(doc_map["readme"], encoding="utf-8")
            row = (
                self.db.query(GeneratedFile)
                .filter(GeneratedFile.project_id == project.id, GeneratedFile.path == "README.md")
                .first()
            )
            if row:
                row.content = doc_map["readme"]
                row.modified_by = "docs"
            else:
                self.db.add(GeneratedFile(
                    project_id=project.id, path="README.md", language="markdown",
                    content=doc_map["readme"], created_by="docs",
                ))
                self.db.commit()

        summary = f"Generated {len(doc_map)} documentation artifacts."
        self._record_execution(
            stage="documentation", action="generate_docs",
            input_summary=f"{len(files)} files, {len(tests)} tests",
            output_summary=summary,
            output={"doc_types": list(doc_map.keys())},
            status="completed",
            duration=time.time() - start,
            tokens_in=result["tokens_in"], tokens_out=result["tokens_out"],
            handoff_to="",
        )
        self._emit("agent_completed", {"action": "generate_docs", "message": summary})
        return {"success": True, "summary": summary, "docs": doc_map}
