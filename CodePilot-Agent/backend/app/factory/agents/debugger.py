"""
Debugging Agent — analyzes failures, fixes code, reruns tests (bounded retries).
"""
import time
from app.factory.agents.base import BaseAgent, register_agent
from app.factory.models import BugReport, GeneratedFile, TestCase, Project
from app.factory.security import project_root, validate_path
from app.factory.agents.qa import QA_Agent
from app.factory.config import settings


@register_agent
class DebuggingAgent(BaseAgent):
    name = "debugger"
    display_name = "Debugging Agent"
    icon = "🐞"
    role = "Fixes failing code through root-cause analysis"
    responsibilities = [
        "Analyze error logs and tracebacks",
        "Identify root causes and affected files",
        "Apply fixes and verify by rerunning tests",
    ]

    def system_prompt(self) -> str:
        return """You are the Debugging Agent in an AI software factory.
A test is failing. Analyze the error and produce a targeted fix.

You MUST respond with ONLY a valid JSON object:
{
  "root_cause": "clear explanation of why the test fails",
  "affected_files": ["file.py", "the files that must change"],
  "fix": [
    {
      "path": "file.py",
      "action": "full_rewrite",
      "content": "the COMPLETE new content of the file"
    }
  ],
  "explanation": "what the fix does and why it resolves the failure",
  "confidence": "high|medium|low"
}

Rules:
- Provide the FULL corrected file content for each file you change — never partial diffs.
- Fix the SOURCE code when the bug is in the source; fix the TEST only if the test itself is wrong (e.g. calls a function with a wrong signature).
- Do not change behavior the requirements demand.
- If the error is an import failure, check the file names and module paths carefully.
- Respond ONLY with the JSON object."""

    def execute(self, project: Project, bug: BugReport) -> dict:
        start = time.time()
        self._emit("agent_started", {
            "action": "fix_bug",
            "message": f"Debugging: {bug.title} (attempt {bug.fix_attempts + 1}/{settings.MAX_DEBUG_RETRIES})",
        })

        # Gather the failing test's file + related source files
        ws = project_root(project.id)
        test_file = None
        for tc in self.db.query(TestCase).filter(TestCase.name == bug.test_name).all():
            test_file = tc.file_path
            break

        src_block = ""
        files = (
            self.db.query(GeneratedFile)
            .filter(GeneratedFile.project_id == project.id)
            .all()
        )
        for f in files:
            content = (f.content or "")[:2000]
            src_block += f"\n===== {f.path} =====\n{content}\n"

        prompt = (
            f"Project: {project.name}\n"
            f"Failing test: {bug.test_name}\n"
            f"Test file: {test_file or 'unknown'}\n\n"
            f"Full error output:\n{bug.error_output[:2000]}\n\n"
            f"All project files (truncated):\n{src_block}\n\n"
            f"Analyze the root cause and produce the fix."
        )

        result = self.ask_llm_json(prompt, temperature=0.1)
        data = result["data"]

        # Apply fixes to real files
        applied = []
        for fix in data.get("fix", []):
            rel = fix.get("path", "")
            content = fix.get("content", "")
            if not rel or not content:
                continue
            try:
                full = validate_path(rel, str(ws))
            except ValueError:
                continue
            full.parent.mkdir(parents=True, exist_ok=True)

            row = (
                self.db.query(GeneratedFile)
                .filter(GeneratedFile.project_id == project.id, GeneratedFile.path == rel)
                .first()
            )
            if row:
                row.previous_content = row.content
                row.content = content
                row.modified_by = "debugger"
                row.change_count += 1
            else:
                row = GeneratedFile(
                    project_id=project.id, path=rel, language="python",
                    content=content, created_by="debugger",
                )
                self.db.add(row)
            full.write_text(content, encoding="utf-8")
            applied.append(rel)
        self.db.commit()

        # Update bug report
        bug.fix_attempts += 1
        bug.root_cause = data.get("root_cause", "")
        bug.suggested_fix = data.get("explanation", "")
        bug.applied_fix = "Rewrote: " + ", ".join(applied)
        bug.affected_files = data.get("affected_files", [])
        bug.status = "fixing"
        self.db.commit()

        # Rerun the tests to verify
        qa = QA_Agent(project.id, self.db)
        rerun = qa._run_pytest(project.id)
        target = bug.test_name
        target_result = rerun["tests"].get(target, {})
        resolved = target_result.get("status") == "passed"

        if resolved:
            bug.status = "fixed"
            from datetime import datetime
            bug.resolved_at = datetime.utcnow()
        elif bug.fix_attempts >= settings.MAX_DEBUG_RETRIES:
            bug.status = "unresolved"
        # else stays "fixing" — orchestrator may retry

        # Update all test statuses from rerun
        for tc_row in self.db.query(TestCase).filter(TestCase.project_id == project.id).all():
            if tc_row.name in rerun["tests"]:
                tc_row.status = rerun["tests"][tc_row.name]["status"]
                tc_row.last_run_output = rerun["tests"][tc_row.name].get("output", "")[:1500]
        self.db.commit()

        summary = (
            f"Fix {'VERIFIED' if resolved else 'NOT resolved'} for {target} "
            f"(attempt {bug.fix_attempts}/{settings.MAX_DEBUG_RETRIES}). "
            f"Root cause: {data.get('root_cause', 'n/a')[:150]}"
        )

        self.remember("fix", bug.test_name, data.get("root_cause", "")[:300])

        self._record_execution(
            stage="debugging", action="fix_bug",
            input_summary=bug.title,
            output_summary=summary,
            output={"root_cause": data.get("root_cause"), "files_changed": applied, "resolved": resolved},
            status="completed",
            duration=time.time() - start,
            tokens_in=result["tokens_in"], tokens_out=result["tokens_out"],
            handoff_to="qa" if not resolved else "security",
        )
        self._emit("agent_completed", {
            "action": "fix_bug", "message": summary, "resolved": resolved,
        })
        return {"success": True, "summary": summary, "resolved": resolved, "data": data}
