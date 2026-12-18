"""
QA / Testing Agent — generates pytest tests and EXECUTES them for real.
"""
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

logger = logging.getLogger("forgeflow.qa")
from app.factory.agents.base import BaseAgent, register_agent
from app.factory.models import (
    AgentTask, GeneratedFile, Requirement, TestCase, BugReport, Project,
)
from app.factory.security import project_root
from app.factory.services.repo_importer import upsert_workspace_file
from app.factory.config import settings


@register_agent
class QA_Agent(BaseAgent):
    name = "qa"
    display_name = "QA Agent"
    icon = "🧪"
    role = "Generates test cases and executes them"
    responsibilities = [
        "Generate test cases from requirements",
        "Run pytest against the generated project",
        "Report pass/fail/skip and detect bugs",
    ]

    def system_prompt(self) -> str:
        return """You are the QA Agent in an AI software factory.
Write complete pytest test files for the generated project.

You MUST respond with ONLY a valid JSON object:
{
  "files": [
    {"path": "tests/test_main.py", "language": "python", "content": "complete pytest file content"}
  ],
  "test_cases": [
    {"name": "test_addition", "description": "verifies calculator addition", "linked_requirement": "FR-1", "file_path": "tests/test_main.py"}
  ],
  "summary": "what the tests cover"
}

Rules:
- Use standard pytest: plain functions named test_*, plain assert.
- Import the project source with normal imports (e.g. `from calculator import add`).
- Tests must be able to run with `python -m pytest tests/ -v` from the project root.
- Cover every functional requirement where testable.
- 5-15 tests for typical projects.
- No mocks unless absolutely required — test the real code.
- Respond ONLY with the JSON object."""

    def execute(self, project: Project) -> dict:
        start = time.time()
        self._emit("agent_started", {"action": "generate_tests", "message": "Generating test suite…"})

        # Gather generated source files (for the LLM to know what to test)
        files = (
            self.db.query(GeneratedFile)
            .filter(GeneratedFile.project_id == project.id)
            .all()
        )
        # Include source content (truncated) so tests match the real API
        src_block = ""
        for f in files:
            if f.path.startswith("test") or "/test" in f.path:
                continue
            content = (f.content or "")[:1500]
            src_block += f"\n===== {f.path} =====\n{content}\n"

        # Include existing test file snippets when enhancing an imported repo so we preserve working tests
        existing_test_block = ""
        if getattr(project, "project_mode", "new") == "import":
            for f in files:
                if f.path.startswith("test") or "/test" in f.path:
                    existing_test_block += f"\n===== EXISTING TEST {f.path} =====\n{(f.content or '')[:1200]}\n"

        reqs = (
            self.db.query(Requirement)
            .filter(Requirement.project_id == project.id, Requirement.kind == "functional")
            .all()
        )
        req_block = "\n".join(f"- [{r.code}] {r.title}: {r.description[:150]}" for r in reqs)

        prompt = (
            f"Project: {project.name} — {project.description[:300]}\n\n"
            f"Requirements to cover:\n{req_block}\n\n"
            f"Source code (may be truncated):\n{src_block}\n\n"
            f"{('Existing test files (keep working assertions & add/extend tests cleanly):' + existing_test_block + chr(10)) if existing_test_block else ''}"
            f"Write the pytest test files and list the test cases."
        )

        result = self.ask_llm_json(prompt, temperature=0.2)
        data = result["data"]

        # Clear old test cases
        self.db.query(TestCase).filter(TestCase.project_id == project.id).delete()
        self.db.commit()

        # Write test files with FileVersion tracking
        written_tests = []
        for fdata in data.get("files", []):
            rel = fdata.get("path", "")
            content = fdata.get("content", "")
            if not rel or not content:
                continue
            try:
                upsert_workspace_file(
                    self.db,
                    project.id,
                    rel,
                    content,
                    author="qa",
                    language="python",
                    summary="QA test suite generation/update",
                )
                written_tests.append(rel)
            except ValueError:
                continue

        # Persist test case metadata
        known_tc_names = set()
        for tc in data.get("test_cases", []):
            tc_name = tc.get("name", "test")
            known_tc_names.add(tc_name)
            self.db.add(TestCase(
                project_id=project.id,
                name=tc_name,
                description=tc.get("description", ""),
                file_path=tc.get("file_path", ""),
                linked_requirement=tc.get("linked_requirement", ""),
            ))
        self.db.commit()

        # ── EXECUTE THE TESTS FOR REAL ─────────────────────────────────────
        exec_result = self._run_pytest(project.id)
        tests = exec_result["tests"]

        # Update test case statuses from real output (including parameterized variants)
        for tc_row in self.db.query(TestCase).filter(TestCase.project_id == project.id).all():
            name = tc_row.name
            if name in tests:
                tc_row.status = tests[name]["status"]
                tc_row.last_run_output = tests[name]["output"][:1500]
                tc_row.run_count += 1
            else:
                param_matches = [info for k, info in tests.items() if k.startswith(f"{name}[")]
                if param_matches:
                    any_fail = any(m["status"] == "failed" for m in param_matches)
                    any_pass = any(m["status"] == "passed" for m in param_matches)
                    tc_row.status = "failed" if any_fail else ("passed" if any_pass else param_matches[0]["status"])
                    tc_row.last_run_output = "\n".join(m["output"] for m in param_matches if m["output"])[:1500]
                    tc_row.run_count += 1
        for name, info in tests.items():
            if name not in known_tc_names:
                self.db.add(TestCase(
                    project_id=project.id,
                    name=name,
                    description="Existing repository test",
                    file_path="",
                    linked_requirement="",
                    status=info["status"],
                    last_run_output=info["output"][:1500],
                    run_count=1,
                ))
        self.db.commit()

        # Record bugs for failures (including collection/import errors when no individual tests ran)
        for name, info in tests.items():
            if info["status"] == "failed":
                self.db.add(BugReport(
                    project_id=project.id,
                    title=f"Test failure: {name}",
                    severity="high",
                    description=info["output"][:800],
                    test_name=name,
                    error_output=info["output"],
                    status="open",
                ))
        if exec_result["exit_code"] not in (0, 5) and not any(t["status"] == "failed" for t in tests.values()):
            raw_err = (exec_result.get("raw_output") or "Pytest collection failed")[:1500]
            self.db.add(BugReport(
                project_id=project.id,
                title="Test collection/import error",
                severity="high",
                description=raw_err[:800],
                test_name="pytest_collection",
                error_output=raw_err,
                status="open",
            ))
        self.db.commit()

        passed = sum(1 for t in tests.values() if t["status"] == "passed")
        failed = sum(1 for t in tests.values() if t["status"] == "failed")
        summary = f"Tests: {passed} passed, {failed} failed (out of {len(tests)})."

        self._record_execution(
            stage="testing", action="generate_and_run_tests",
            input_summary=f"{len(reqs)} requirements, {len(files)} source files",
            output_summary=summary,
            output={"summary": exec_result["summary"], "raw": exec_result["raw_output"][:3000], "tests": tests},
            status="completed",
            duration=time.time() - start,
            tokens_in=result["tokens_in"], tokens_out=result["tokens_out"],
            handoff_to="debugger" if failed else "security",
        )
        self._emit("agent_completed", {
            "action": "run_tests", "message": summary,
            "passed": passed, "failed": failed,
        })
        return {
            "success": True, "summary": summary,
            "passed": passed, "failed": failed,
            "tests": tests, "raw_output": exec_result["raw_output"],
        }

    def _run_pytest(self, project_id: str) -> dict:
        """Run pytest in the isolated project workspace. Returns per-test results."""
        ws = project_root(project_id)
        try:
            env = os.environ.copy()
            extra = [str(ws)]
            if (ws / "src").is_dir():
                extra.append(str(ws / "src"))
            env["PYTHONPATH"] = os.pathsep.join(extra + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))
            cmd = [sys.executable, "-m", "pytest"]
            targeted_tests_dir = (ws / "tests").is_dir()
            if targeted_tests_dir:
                cmd.append("tests/")
            cmd.extend(["-v", "--tb=short", "--no-header"])
            proc = subprocess.run(
                cmd,
                cwd=str(ws),
                env=env,
                capture_output=True,
                text=True,
                timeout=settings.COMMAND_TIMEOUT * 2,
                encoding="utf-8", errors="replace",
            )
            # Fallback to full workspace discovery if tests/ exists but collected 0 tests
            if proc.returncode == 5 and targeted_tests_dir:
                proc = subprocess.run(
                    [sys.executable, "-m", "pytest", "-v", "--tb=short", "--no-header"],
                    cwd=str(ws),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=settings.COMMAND_TIMEOUT * 2,
                    encoding="utf-8", errors="replace",
                )
            output = (proc.stdout or "") + (proc.stderr or "")
            exit_code = proc.returncode
            logger.info("QA pytest ws=%s exit=%s len=%s", ws.name, exit_code, len(output))
        except subprocess.TimeoutExpired:
            return {"tests": {}, "summary": "Test execution timed out", "raw_output": "TIMEOUT", "exit_code": -1}
        except Exception as exc:
            return {"tests": {}, "summary": f"Could not run tests: {exc}", "raw_output": str(exc), "exit_code": -1}

        # Parse per-test results from pytest -v output
        tests = {}
        current = None
        for line in output.splitlines():
            line = line.strip()
            # PASSED / FAILED lines look like:  tests/test_x.py::test_name PASSED [ 12%]
            if "::" in line and ("PASSED" in line or "FAILED" in line or "SKIPPED" in line or "ERROR" in line):
                parts = line.split()
                test_id = parts[0] if parts else ""
                name = test_id.split("::")[-1]
                if "PASSED" in line:
                    status = "passed"
                elif "FAILED" in line:
                    status = "failed"
                elif "SKIPPED" in line:
                    status = "skipped"
                else:
                    status = "failed"
                tests[name] = {"status": status, "output": ""}
                current = name
            elif current and line and not line.startswith(("=", "-", "FAILED", "PASSED", "tests")):
                # Capture failure detail under the last-seen test
                if tests.get(current, {}).get("status") == "failed":
                    tests[current]["output"] += line + "\n"
        # Better failure detail: pull from short traceback sections
        if proc.returncode != 0:
            failure_sections = output.split("=" * 70)
            for section in failure_sections:
                if "FAILED" in section or "Error" in section or "assert" in section:
                    for name in tests:
                        if name in section and tests[name]["status"] == "failed":
                            tests[name]["output"] = section.strip()[:1200]

        passed = sum(1 for t in tests.values() if t["status"] == "passed")
        failed = sum(1 for t in tests.values() if t["status"] == "failed")
        summary = f"{passed} passed, {failed} failed, exit_code={exit_code}"
        return {"tests": tests, "summary": summary, "raw_output": output, "exit_code": exit_code}

    def rerun_failed(self, project_id: str) -> dict:
        """Public helper — rerun only the previously-failed tests."""
        ws = project_root(project_id)
        try:
            cmd = [sys.executable, "-m", "pytest"]
            if (ws / "tests").is_dir():
                cmd.append("tests/")
            cmd.extend(["-v", "--tb=short", "--lf", "--no-header"])
            proc = subprocess.run(
                cmd,
                cwd=str(ws),
                capture_output=True,
                text=True,
                timeout=settings.COMMAND_TIMEOUT * 2,
                encoding="utf-8", errors="replace",
            )
            output = (proc.stdout or "") + (proc.stderr or "")
        except Exception as exc:
            return {"tests": {}, "raw_output": str(exc), "exit_code": -1}
        # Same parse
        result = {"tests": self._parse(output), "raw_output": output, "exit_code": proc.returncode}
        result["summary"] = f"{sum(1 for t in result['tests'].values() if t['status']=='passed')} passed after rerun"
        return result

    @staticmethod
    def _parse(output: str) -> dict:
        tests = {}
        for line in output.splitlines():
            if "::" in line and any(k in line for k in ("PASSED", "FAILED", "SKIPPED", "ERROR")):
                parts = line.split()
                name = parts[0].split("::")[-1]
                status = "passed" if "PASSED" in line else "skipped" if "SKIPPED" in line else "failed"
                tests[name] = {"status": status, "output": line[:500]}
        return tests
