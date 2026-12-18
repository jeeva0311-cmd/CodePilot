"""
Intelligent Intent Router — classifies every user message into:
  - "chat"    : General queries, explanations, content writing, code snippets -> CodePilot chat
  - "task"    : Inspecting/editing/debugging/testing existing workspace files -> CodePilot agent
  - "factory" : Building a new software application / system / multi-file project -> Factory 7-agent pipeline

Combines deterministic fast-path signals (explicit file mentions in existing workspace,
pure greetings / content writing, explicit new-app build specs) with a structured LLM
classifier and regex fallback.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Optional

logger = logging.getLogger("codepilot.intent")

IntentMode = Literal["chat", "task", "factory"]

_INTENT_CACHE: dict[str, "IntentDecision"] = {}

# ── Pattern sets ──────────────────────────────────────────────────────────────
_CONVERSATIONAL_PATTERNS = [
    r"^\s*(hi|hello|hey|good (morning|afternoon|evening)|howdy|greetings)[!.,\s]*$",
    r"^\s*how are you[?!.,\s]*$",
    r"^\s*what (is|are|can) (you|this|codepilot)[?.,\s]*$",
    r"^\s*(thanks?|thank you|cheers|great|awesome|cool)[!.,\s]*$",
    r"^\s*(yes|no|ok|okay|sure|alright)[!.,\s]*$",
    r"\bi want to learn\b",
    r"\bexplain (to me )?(what|how|why)\b",
    r"\bwhat (is|are) [a-z]",
    r"\bhow do(es)? [a-z]",
    r"\bgive me an example\b",
    r"\bwhat(?:'s| is) the difference between\b",
    r"\bteach me\b",
]

_WRITING_CONTENT_PATTERNS = [
    r"\bwrite (a |an )?(email|letter|essay|poem|story|introduction|bio|message|report|summary|description|cover letter|linkedin|profile|tweet|post)\b",
    r"\bwrite (a |an )?(professional|formal|informal|friendly|short|brief)\b",
    r"\bdraft (a |an )\b",
    r"\bcompose (a |an )\b",
    r"\bwrite me (a |an )?\d",
    r"\bwrite me (a |an )?(short|brief|quick|simple)\b",
]

_CODING_TASK_PATTERNS = [
    r"\binspect (the |my |this )?(project|codebase|repo|repository|workspace)\b",
    r"\b(fix|debug|find|identify|resolve) (the |a |this |all )?(bug|bugs|error|errors|issue|issues|failure|failures|problem)\b",
    r"\b(read|open|show|edit|modify|update|change|rename|move|delete|remove) (the |this |my )?(file|code|source|function|method|class)\b",
    r"\brun (the |my |all )?(test|tests|pytest|unittest|command|script|lint)\b",
    r"\b(list|show) (the |all )?(files|directory|folders)\b",
    r"\bgit (status|log|diff|branch)\b",
    r"\bsearch (the |my |this )?(code|codebase|project|files)\b",
    r"\brefactor\b",
    r"\badd (a |an )?(feature|function|method|endpoint|test|route|check) to\b",
    r"\b(modify|update|change) (the |this |my )?code\b",
    r"\bcreate (a |an )?(file|script|module) ([a-zA-Z0-9_./-]+\.\w+)\b",
]

_FACTORY_PATTERNS = [
    r"\bbuild (me )?(a |an )(complete |full |working |functional |new |production )?[\w\s-]{0,40}\b(app|application|system|platform|service|api|website|web app|cli|bot|dashboard|microservice|project)\b",
    r"\bcreate (a |an )(complete |full |working |functional |new )?[\w\s-]{0,40}\b(application|system|platform|service|web app|dashboard|api|cli tool)\b",
    r"\bdevelop (a |an )[\w\s-]{0,40}\b(application|app|system|software|tool|service|platform)\b",
    r"\bmake (a |an )(complete |full |working |functional )?[\w\s-]{0,40}\b(application|app|system|software|web app)\b",
    r"\b(build|create|develop|make) (a |an )?(full.?stack|end.?to.?end|complete|production)\b",
    r"\b(requirements|tests?|documentation|readme)\b.*\b(and|with|including)\b.*\b(tests?|code|documentation|readme)\b",
    r"\bi (want|need|would like) (to build|to create|to develop|to make) (a |an )?(new |complete |full )?[\w\s-]{0,40}\b(app|application|system|tool|service|api|website)\b",
    r"\bdesign and (implement|build|create|develop)\b",
    r"\b(create|build|develop) a (python|javascript|typescript|react|fastapi|flask|django|node|java|go|rust) (app|application|project|system|tool|service|api)\b",
    r"\bfrom scratch\b",
]

_CONV_RE = [re.compile(p, re.IGNORECASE) for p in _CONVERSATIONAL_PATTERNS]
_WRITING_RE = [re.compile(p, re.IGNORECASE) for p in _WRITING_CONTENT_PATTERNS]
_TASK_RE = [re.compile(p, re.IGNORECASE) for p in _CODING_TASK_PATTERNS]
_FACTORY_RE = [re.compile(p, re.IGNORECASE) for p in _FACTORY_PATTERNS]

_TASK_KEYWORDS = {
    "file", "code", "project", "run", "test", "tests", "pytest", "debug",
    "fix", "error", "bug", "script", "function", "implement", "refactor",
    "workspace", "command", "delete", "move", "rename", "edit",
}

_FILE_REF_RE = re.compile(r"\b[\w./-]+\.(?:py|js|ts|jsx|tsx|json|md|html|css|yml|yaml|toml|sql|txt)\b")

_STRUCTURED_INTENT_PROMPT = """Classify the user's message into exactly one execution mode:
- "CHAT": General questions, conceptual explanations, math, writing prose/emails/docs, or short illustrative code snippets in chat (no workspace changes, no new app).
- "TASK": Operating on files/code/tests/commands in the CURRENT workspace (inspect, read, edit, fix bugs, add a function/test to an existing file, move/delete files, run pytest).
- "FACTORY": Building an entirely NEW software application, API, CLI tool, dashboard, or multi-file system from scratch (full SDLC pipeline: requirements -> architecture -> coding -> testing -> docs).

Rules:
1. If the user references an existing file in the workspace or asks to fix/update/run/test current code -> "TASK".
2. If the user asks to build/create/develop a new app/application/system/tool/API/website from scratch -> "FACTORY".
3. If the user asks a question, explanation, or non-workspace writing -> "CHAT".

Workspace summary: {ws_hint}
Message: {prompt}

Reply ONLY with valid JSON: {{"mode": "CHAT|TASK|FACTORY", "confidence": 0.0-1.0, "reason": "brief reason"}}"""


@dataclass
class IntentDecision:
    mode: IntentMode
    confidence: float
    source: str
    reason: str


def clear_intent_cache():
    _INTENT_CACHE.clear()


def _mentions_existing_workspace_file(prompt: str, workspace: str) -> bool:
    if not workspace:
        return False
    ws = Path(workspace)
    if not ws.exists():
        return False
    for match in _FILE_REF_RE.findall(prompt):
        try:
            if (ws / match).exists():
                return True
        except Exception:
            pass
    return False


def classify_intent_rules(prompt: str, workspace: str = "") -> IntentDecision:
    """Deterministic rule-based intent classifier."""
    p = (prompt or "").strip()
    if not p:
        return IntentDecision(mode="chat", confidence=1.0, source="rules", reason="Empty prompt")

    # 1. Pure content writing or greetings
    if any(r.search(p) for r in _WRITING_RE):
        return IntentDecision(mode="chat", confidence=0.95, source="rules", reason="Content writing request")
    if any(r.search(p) for r in _CONV_RE) and not any(r.search(p) for r in _TASK_RE) and not any(r.search(p) for r in _FACTORY_RE):
        return IntentDecision(mode="chat", confidence=0.9, source="rules", reason="Conversational query")

    # 2. Explicit reference to an existing file in the workspace -> TASK (unless clearly asking to build a brand new app)
    existing_file = _mentions_existing_workspace_file(p, workspace)
    has_task_match = any(r.search(p) for r in _TASK_RE)
    has_factory_match = any(r.search(p) for r in _FACTORY_RE)

    if existing_file and not has_factory_match:
        return IntentDecision(mode="task", confidence=0.92, source="rules", reason="References existing workspace file")

    if has_task_match and not has_factory_match:
        return IntentDecision(mode="task", confidence=0.9, source="rules", reason="Workspace coding task pattern")

    if has_factory_match:
        # Distinguish "add a feature to existing app" vs "build a new app"
        if re.search(r"\b(in|to) (my|this|the) (existing|current) (app|project|code|file)\b", p, re.IGNORECASE):
            return IntentDecision(mode="task", confidence=0.85, source="rules", reason="Modifying existing project")
        return IntentDecision(mode="factory", confidence=0.9, source="rules", reason="New software-building request")

    # 3. Short prompts without task keywords default to chat
    words = set(re.findall(r"[a-z]+", p.lower()))
    if len(p) < 80 and not (words & _TASK_KEYWORDS):
        return IntentDecision(mode="chat", confidence=0.75, source="rules", reason="Short general prompt")

    if words & _TASK_KEYWORDS:
        return IntentDecision(mode="task", confidence=0.7, source="rules", reason="Contains workspace task keywords")

    return IntentDecision(mode="chat", confidence=0.7, source="rules", reason="Default general query")


def _parse_llm_intent(raw: str) -> Optional[IntentDecision]:
    txt = (raw or "").strip()
    if not txt:
        return None
    # Try JSON parse first
    if txt.startswith("```"):
        parts = txt.split("```")
        if len(parts) >= 2:
            txt = parts[1].lstrip("json").strip()
    start = txt.find("{")
    end = txt.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(txt[start:end + 1])
            mode_val = str(obj.get("mode", "")).strip().lower()
            if mode_val in ("chat", "task", "factory"):
                conf = float(obj.get("confidence", 0.85))
                reason = str(obj.get("reason", ""))[:160]
                return IntentDecision(
                    mode=mode_val,  # type: ignore[arg-type]
                    confidence=max(0.0, min(1.0, conf)),
                    source="llm",
                    reason=reason or "LLM classification",
                )
        except Exception:
            pass

    upper = txt.upper()
    for token, mode in (("FACTORY", "factory"), ("TASK", "task"), ("CHAT", "chat")):
        if token in upper:
            return IntentDecision(mode=mode, confidence=0.8, source="llm", reason="LLM keyword classification")  # type: ignore[arg-type]
    return None


class IntentRouter:
    """Routes user prompts to chat, task (CodePilot), or factory (ForgeFlow)."""

    def classify(self, prompt: str, workspace: str = "", use_llm: bool = True) -> IntentDecision:
        key_raw = f"{workspace}::{(prompt or '')[:300]}"
        phash = hashlib.md5(key_raw.encode("utf-8", errors="replace")).hexdigest()
        cached = _INTENT_CACHE.get(phash)
        if cached is not None:
            return cached

        rule_decision = classify_intent_rules(prompt, workspace=workspace)

        # High-confidence deterministic cases skip extra LLM round-trip when unmistakable
        if not use_llm or rule_decision.confidence >= 0.92:
            decision = rule_decision
        else:
            decision = self._classify_via_llm(prompt, workspace) or rule_decision
            # Guardrail: if prompt explicitly mentions an existing workspace file and LLM says factory without "from scratch", prefer task
            if decision.mode == "factory" and _mentions_existing_workspace_file(prompt, workspace) and "from scratch" not in prompt.lower():
                decision = IntentDecision(
                    mode="task",
                    confidence=0.88,
                    source="hybrid",
                    reason="Prompt targets an existing workspace file",
                )

        _INTENT_CACHE[phash] = decision
        if len(_INTENT_CACHE) > 500:
            oldest = next(iter(_INTENT_CACHE))
            del _INTENT_CACHE[oldest]
        return decision

    def _classify_via_llm(self, prompt: str, workspace: str) -> Optional[IntentDecision]:
        from app.agent.llm_client import llm_client
        ws_hint = "none"
        if workspace:
            ws = Path(workspace)
            if ws.exists():
                try:
                    entries = [e.name for e in sorted(ws.iterdir()) if not e.name.startswith(".")][:12]
                    ws_hint = ", ".join(entries) if entries else "empty directory"
                except Exception:
                    ws_hint = workspace
        query = _STRUCTURED_INTENT_PROMPT.format(ws_hint=ws_hint, prompt=(prompt or "")[:700])
        try:
            res = llm_client.chat(
                messages=[{"role": "user", "content": query}],
                tools=None,
                max_tokens=80,
                temperature=0.0,
                bypass_semaphore=True,
                task_type="intent",
            )
            return _parse_llm_intent(res.get("content") or "")
        except Exception as exc:
            logger.debug(f"LLM intent classification unavailable, using rules: {exc}")
            return None


intent_router = IntentRouter()
