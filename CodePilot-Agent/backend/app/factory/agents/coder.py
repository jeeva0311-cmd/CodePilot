"""
Coding Agent — generates actual project files into the isolated workspace.
"""
import time
from app.factory.agents.base import BaseAgent, register_agent
from app.factory.models import AgentTask, ArchitectureDecision, Requirement, GeneratedFile, Project
from app.factory.services.repo_importer import upsert_workspace_file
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
    {"path": "relative/path.py", "language": "python", "action": "create|modify|delete", "content": "the COMPLETE file content as a single string (empty only if action=delete)", "purpose": "what this file does"}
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
            .order_by(GeneratedFile.path.asc())
            .all()
        )
        existing_block = "\n".join(f"- {f.path} ({len(f.content or '')} chars, by {f.created_by})" for f in existing) or "(none yet)"

        # When enhancing an imported codebase, include relevant existing file contents so edits preserve working code
        is_import = getattr(project, "project_mode", "new") == "import"
        existing_contents = ""
        if is_import and existing:
            task_text = f"{task.title} {task.description}".lower()
            ordered = sorted(
                existing,
                key=lambda f: (0 if (f.path.lower() in task_text or f.path.split("/")[-1].lower() in task_text) else 1, len(f.content or "")),
            )
            used = 0
            chunks = []
            for f in ordered:
                if f.path.startswith("test") or "/test" in f.path:
                    continue
                part = f"\n===== EXISTING {f.path} =====\n{(f.content or '')[:2200]}\n"
                if used + len(part) > 10000 and chunks:
                    break
                chunks.append(part)
                used += len(part)
            existing_contents = "".join(chunks)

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
        mems = self.recall(memory_types=["decision", "convention", "repo_scan"])
        if mems:
            mem_block = "\n".join(f"- {m['key']}: {m['content'][:180]}" for m in mems[-12:])

        repo_ctx = self.repo_context_block(project)
        prompt = (
            f"Project: {project.name} (mode={getattr(project, 'project_mode', 'new')})\n"
            f"Goal/Idea: {project.description[:500]}\n\n"
            f"{(repo_ctx + chr(10) + chr(10)) if repo_ctx else ''}"
            f"Requirements to satisfy:\n{req_block}\n\n"
            f"Architecture:\n{arch_block}\n\n"
            f"Existing files in workspace:\n{existing_block}\n\n"
            f"{('Relevant existing source files (preserve working functionality when modifying):' + existing_contents + chr(10)) if existing_contents else ''}"
            f"Project memory:\n{mem_block or '(none)'}\n\n"
            f"Current task: {task.title}\n"
            f"Task details: {task.description}\n\n"
            f"{'Modify only the files needed for this task while keeping untouched features intact. ' if is_import else ''}"
            "Generate the files for this task. Complete contents only."
        )

        result = self.ask_llm_json(prompt, temperature=0.2)
        data = result["data"]
        files_data = data.get("files", [])

        existing_map = {f.path: f for f in existing}
        written = []
        deleted = []
        skipped_approval = []

        for fdata in files_data:
            rel_path = (fdata.get("path") or "").replace("\\", "/").lstrip("/")
            content = fdata.get("content", "")
            action_req = (fdata.get("action") or "").strip().lower()
            if not rel_path:
                continue
            if action_req != "delete" and not content:
                continue

            ex_row = existing_map.get(rel_path)
            is_destructive = (action_req == "delete" and ex_row is not None) or (
                is_import and getattr(project, "require_approval", False) and ex_row is not None and ex_row.created_by == "import"
            )
            if is_destructive:
                from app.factory.agents.orchestrator import _request_approval
                gate = "destructive_change" if action_req == "delete" else "file_overwrite"
                summary_msg = (
                    f"Delete existing file: {rel_path}"
                    if action_req == "delete"
                    else f"Modify existing imported file: {rel_path}"
                )
                decision = _request_approval(
                    self.db,
                    project.id,
                    gate=gate,
                    requested_by="coder",
                    summary=summary_msg,
                    payload={
                        "path": rel_path,
                        "action": action_req or "modify",
                        "task": task.title,
                        "previous_preview": (ex_row.content or "")[:600] if ex_row else "",
                        "proposed_preview": (content or "")[:600],
                    },
                )
                if decision != "approved":
                    skipped_approval.append(rel_path)
                    self._emit("agent_message", {"message": f"Skipped unapproved change to {rel_path} ({decision})"})
                    continue

            try:
                res_write = upsert_workspace_file(
                    self.db,
                    project.id,
                    rel_path,
                    None if action_req == "delete" else content,
                    author="coder",
                    language=fdata.get("language", ""),
                    action_override="delete" if action_req == "delete" else None,
                    summary=fdata.get("purpose", "") or task.title,
                )
                if res_write["action"] == "deleted":
                    deleted.append(rel_path)
                else:
                    written.append(rel_path)
            except ValueError as exc:
                self._emit("tool_error", {"message": str(exc)})
                continue

        self.remember("convention", "files_generated", ", ".join((written + deleted)[:20]))

        parts_sum = []
        if written:
            parts_sum.append(f"Wrote {len(written)} file(s): {', '.join(written[:6])}" + ("…" if len(written) > 6 else ""))
        if deleted:
            parts_sum.append(f"Deleted {len(deleted)} file(s): {', '.join(deleted[:4])}")
        if skipped_approval:
            parts_sum.append(f"Skipped {len(skipped_approval)} unapproved change(s)")
        summary = "; ".join(parts_sum) or "No file changes applied"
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
