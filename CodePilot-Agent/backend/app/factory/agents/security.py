"""
Security Review Agent — heuristic scans + LLM assessment of the generated code.
"""
import time
from app.factory.agents.base import BaseAgent, register_agent
from app.factory.models import GeneratedFile, Project
from app.factory.security import scan_for_secrets, scan_insecure_patterns
from app.factory.config import settings


@register_agent
class SecurityAgent(BaseAgent):
    name = "security"
    display_name = "Security Review Agent"
    icon = "🛡️"
    role = "Audits generated code for vulnerabilities"
    responsibilities = [
        "Detect exposed secrets and unsafe patterns",
        "Review dependency and configuration risks",
        "Produce a security report",
    ]

    def system_prompt(self) -> str:
        return """You are the Security Review Agent in an AI software factory.
Assess the security posture of the described project.

You MUST respond with ONLY a valid JSON object:
{
  "overall_risk": "low|medium|high|critical",
  "findings": [
    {"severity": "critical|high|medium|low|info", "title": "...", "description": "...", "file": "which file or 'general'", "recommendation": "how to fix"}
  ],
  "dependency_risks": "any concerns about dependencies used, or 'none identified'",
  "summary": "overall security assessment in 2-3 sentences"
}

Rules:
- Only report REAL issues you can identify from the code — do not invent generic findings.
- If the code is clean, return an empty findings list and overall_risk "low".
- Respond ONLY with the JSON object."""

    def execute(self, project: Project) -> dict:
        start = time.time()
        self._emit("agent_started", {"action": "security_review", "message": "Scanning for security issues…"})

        files = (
            self.db.query(GeneratedFile)
            .filter(GeneratedFile.project_id == project.id)
            .all()
        )

        # ── Phase 1: deterministic heuristic scans (always run, real data) ──
        heuristic_findings = []
        for f in files:
            content = f.content or ""
            for finding in scan_for_secrets(content):
                heuristic_findings.append({
                    "severity": "critical",
                    "title": "Hardcoded secret detected",
                    "description": f"Possible secret in {f.path} line {finding['line']}",
                    "file": f.path,
                    "recommendation": "Move the secret to an environment variable",
                })
            for finding in scan_insecure_patterns(content):
                heuristic_findings.append({
                    "severity": "high",
                    "title": finding["issue"],
                    "description": f"{finding['excerpt']} (line {finding['line']})",
                    "file": f.path,
                    "recommendation": "Remove or replace the unsafe pattern",
                })

        # ── Phase 2: LLM contextual review ───────────────────────────────────
        src_block = ""
        for f in files[:10]:
            src_block += f"\n===== {f.path} =====\n{(f.content or '')[:1200]}\n"

        prompt = (
            f"Project: {project.name} — {project.description[:200]}\n\n"
            f"Generated code (truncated):\n{src_block}\n\n"
            f"Heuristic scan already found {len(heuristic_findings)} issue(s) "
            f"(these are already recorded — add any OTHER issues you see).\n\n"
            f"Produce the security assessment JSON."
        )

        try:
            result = self.ask_llm_json(prompt, temperature=0.1)
            data = result["data"]
            llm_findings = data.get("findings", [])
            overall = data.get("overall_risk", "low")
            summary = data.get("summary", "")
            tokens = (result["tokens_in"], result["tokens_out"])
        except (ValueError, ConnectionError) as exc:
            # Heuristics still run — degrade gracefully
            data = {"findings": [], "overall_risk": "unknown", "summary": f"LLM review unavailable: {exc}"}
            llm_findings = []
            overall = "medium" if heuristic_findings else "low"
            summary = f"Heuristic-only review: {len(heuristic_findings)} finding(s). LLM unavailable."
            tokens = (0, 0)

        all_findings = heuristic_findings + llm_findings
        critical = sum(1 for f in all_findings if f.get("severity") == "critical")
        high = sum(1 for f in all_findings if f.get("severity") == "high")

        if not summary:
            summary = f"Security review complete: {len(all_findings)} finding(s), {critical} critical, {high} high."

        self._record_execution(
            stage="security", action="review",
            input_summary=f"{len(files)} files scanned",
            output_summary=summary,
            output={"findings": all_findings, "overall_risk": overall},
            status="completed",
            duration=time.time() - start,
            tokens_in=tokens[0], tokens_out=tokens[1],
            handoff_to="docs",
        )
        self._emit("agent_completed", {"action": "security_review", "message": summary})
        return {
            "success": True, "summary": summary,
            "findings": all_findings, "overall_risk": overall,
            "critical": critical, "high": high,
        }
