"""
Coding Agent — generates actual project files into the isolated workspace.
"""
import time
from app.factory.agents.base import BaseAgent, register_agent
from app.factory.models import AgentTask, ArchitectureDecision, Requirement, GeneratedFile, Project
from app.factory.security import project_root, validate_path
from app.factory.config import settings


@register_agent
class CodingAgent(BaseAgent):
    name = "coder"
    display_name = "Coding Agent"
    icon = "💻"
    role = "Generates the actual source code files"
    responsibilities = [
        "Write real, runnable code files",
        "Follow the approved architecture and requirements",
        "Support iterative modifications",
    ]

    def system_prompt(self) -> str:
        return """You are the Coding Agent in an AI software factory.
Write complete, working code files for the assigned task.

You MUST respond with ONLY a valid JSON object:
{
  "files": [
    {"path": "relative/path.py", "language": "python", "content": "the COMPLETE file content as a single string", "purpose": "what this file does"}
  ],
  "summary": "one-paragraph description of what was implemented",
  "requirements_covered": ["FR-1", "FR-3"],
  "entry_point": "main.py",
  "run_instructions": "how to run the application, e.g. 'python main.py'"
}

Rules:
- Write COMPLETE file contents — never placeholders, never "TODO", never "... rest of code".
- Python files must be syntactically valid and importable.
- Include a main.py (or the planned entry point) that actually runs.
- Test files go in tests/ and use plain pytest style (no framework config needed).
- Keep dependencies to the Python standard library + pytest for tests unless the architecture requires otherwise.
- If a requirements.txt is needed, generate it.
- The code must actually work when executed with python.
- Respond ONLY with the JSON object."""

    def execute(self, project: Project, task: AgentTask) -> dict:
        start = time.time()
        self._emit("agent_started", {
            "action": "generate_code",
            "message": f"Coding: {task.title}…",
            "task_id": task.id,
        })

        # Context: architecture + memory + already-generated files
        arch = (
            self.db.query(ArchitectureDecision)
            .filter(ArchitectureDecision.project_id == project.id)
            .first()
        )
        existing = (
            self.db.query(GeneratedFile)
            .filter(GeneratedFile.project_id == project.id)
            .all()
        )
        existing_block = "\n".join(f"- {f.path} ({len(f.content or '')} chars)" for f in existing) or "(none yet)"

        reqs = (
            self.db.query(Requirement)
            .filter(Requirement.project_id == project.id, Requirement.kind == "functional")
            .all()
        )
        req_block = "\n".join(f"- [{r.code}] {r.title}" for r in reqs)

        arch_block = ""
        if arch:
            struct = "\n".join(f"  {p}" for p in (arch.project_structure or []))
            arch_block = f"Style: {arch.style}\nPlanned structure:\n{struct}\nEntry: see architecture"

        mem_block = ""
        mems = self.recall(memory_types=["decision", "convention"])
        if mems:
            mem_block = "\n".join(f"- {m['key']}: {m['content'][:150]}" for m in mems[-12:])

        prompt = (
            f"Project: {project.name}\n"
            f"Idea: {project.description[:500]}\n\n"
            f"Requirements to satisfy:\n{req_block}\n\n"
            f"Architecture:\n{arch_block}\n\n"
            f"Already generated files:\n{existing_block}\n\n"
            f"Project memory:\n{mem_block or '(none)'}\n\n"
            f"Current task: {task.title}\n"
            f"Task details: {task.description}\n\n"
            f"Generate the files for this task. Complete contents only."
        )

        result = self.ask_llm_json(prompt, temperature=0.2)
        data = result["data"]
        files_data = data.get("files", [])

        ws = project_root(project.id)
        written = []

        for fdata in files_data:
            rel_path = fdata.get("path", "")
            content = fdata.get("content", "")
            if not rel_path or not content:
                continue
            try:
                full = validate_path(rel_path, str(ws))
            except ValueError as exc:
                self._emit("tool_error", {"message": str(exc)})
                continue
            full.parent.mkdir(parents=True, exist_ok=True)

            # Track previous content for diff viewer
            row = (
                self.db.query(GeneratedFile)
                .filter(GeneratedFile.project_id == project.id, GeneratedFile.path == rel_path)
                .first()
            )
            if row:
                row.previous_content = row.content
                row.content = content
                row.modified_by = "coder"
                row.change_count += 1
                row.language = fdata.get("language", full.suffix.lstrip("."))
            else:
                row = GeneratedFile(
                    project_id=project.id,
                    path=rel_path,
                    language=fdata.get("language", full.suffix.lstrip(".") or "text"),
                    content=content,
                    created_by="coder",
                )
                self.db.add(row)

            full.write_text(content, encoding="utf-8")
            written.append(rel_path)

        self.db.commit()
        self.remember("convention", "files_generated", ", ".join(written[:20]))

        summary = (
            f"Wrote {len(written)} file(s): {', '.join(written[:6])}"
            + ("…" if len(written) > 6 else "")
        )
        self._record_execution(
            stage="coding", action="generate_code",
            input_summary=task.title,
            output_summary=summary, output=data, status="completed",
            duration=time.time() - start,
            tokens_in=result["tokens_in"], tokens_out=result["tokens_out"],
            handoff_to="qa",
        )
        self._emit("agent_completed", {"action": "generate_code", "message": summary, "files": written})
        return {"success": True, "summary": summary, "data": data, "files_written": written}
