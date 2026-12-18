"""
Agent context manager — maintains the message history sent to the LLM.

The `messages` property gives direct read/write access to the raw history list
so the compactor and repo-context injector can replace it atomically without
going through add_* helpers. The list excludes the system prompt; `get_messages()`
reattaches it at call time, preserves pinned system context (repo context and
compaction summaries), avoids splitting tool_calls from tool responses, and
strips internal metadata keys (e.g. `_compacted`, `_repo_context`) before API calls.
"""
import json
from typing import Optional

from app.agent.compactor import (
    is_compacted_summary_message,
    is_repo_context_message,
    sanitize_message,
)


class AgentContext:
    def __init__(self, system_prompt: str, max_messages: int = 60):
        self._system_prompt = system_prompt
        self._max_messages = max_messages
        self._messages: list[dict] = []

    # ── Public property — allows direct replacement (compactor / inject) ──────
    @property
    def messages(self) -> list[dict]:
        """The raw history list (excludes system prompt). Settable."""
        return self._messages

    @messages.setter
    def messages(self, value: list[dict]):
        self._messages = value

    # ── Mutation helpers ──────────────────────────────────────────────────────
    def add_user(self, content: str):
        self._messages.append({"role": "user", "content": content})

    def add_assistant(self, content: Optional[str], tool_calls: Optional[list] = None):
        msg: dict = {"role": "assistant"}
        if content:
            msg["content"] = content
        if tool_calls:
            msg["tool_calls"] = [
                {
                    "id": tc["id"],
                    "type": "function",
                    "function": {
                        "name": tc["name"],
                        "arguments": json.dumps(tc["arguments"]),
                    },
                    **({"_thought_signature": tc["thought_signature"]} if tc.get("thought_signature") else {}),
                }
                for tc in tool_calls
            ]
        if "content" not in msg:
            msg["content"] = None
        self._messages.append(msg)

    def add_tool_result(self, tool_call_id: str, tool_name: str, content: str):
        # Truncate very long tool results to avoid blowing the context window
        if len(content) > 8000:
            content = content[:7800] + "\n… [output truncated] …"
        self._messages.append({
            "role": "tool",
            "tool_call_id": tool_call_id,
            "name": tool_name,
            "content": content,
        })

    def load_history(self, prior_messages: list[dict]):
        """Prepend/extend prior conversation turns safely."""
        for m in prior_messages:
            if m and m.get("role"):
                self._messages.append(dict(m))

    def get_messages(self) -> list[dict]:
        """Return messages in clean OpenAI format, with the system prompt prepended."""
        msgs = [{"role": "system", "content": self._system_prompt}]

        # Keep pinned repo context & latest compaction summary even when trimming
        pinned: list[dict] = []
        rest: list[dict] = []
        for m in self._messages:
            if is_repo_context_message(m) or is_compacted_summary_message(m):
                pinned.append(m)
            else:
                rest.append(m)

        # Keep only the latest compaction summary if multiple exist in raw list
        repo_msgs = [m for m in pinned if is_repo_context_message(m)]
        comp_msgs = [m for m in pinned if is_compacted_summary_message(m)]
        pinned_clean = repo_msgs[-1:] + comp_msgs[-1:]

        limit = max(1, self._max_messages - len(pinned_clean))
        if len(rest) > limit:
            history = list(rest[-limit:])
            # Never start trimmed history with an orphaned tool response
            while history and history[0].get("role") == "tool":
                history.pop(0)
        else:
            history = list(rest)

        for m in pinned_clean + history:
            msgs.append(sanitize_message(m))
        return msgs

    def message_count(self) -> int:
        return len(self._messages)

    def clear(self):
        self._messages = []
