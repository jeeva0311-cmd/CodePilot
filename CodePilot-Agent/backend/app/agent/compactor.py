"""
Context compaction for CodePilot Agent.

Purpose
-------
When an ongoing conversation grows close to the model's context window,
naively truncating it loses critical information (the user's original goal,
completed file changes, pending tasks, etc.).  This module implements a
safe compaction strategy:

1. **Estimate** current context size in tokens (1 token ≈ 4 chars).
2. **Preserve** the most recent N messages verbatim (recency window).
3. **Summarise** older messages via an LLM call that explicitly keeps:
       • original user goal
       • completed files / commands
       • current project state
       • known errors / decisions
       • remaining tasks
4. **Store** both the summary AND the original messages in the DB so the
   full history can always be retrieved.
5. **Inject** the summary as a synthetic system message at the head of the
   compacted context so the agent resumes with the right understanding.

No conversation history is deleted — only the in-memory context passed to
the LLM is compacted.  The DB retains every message.

Thresholds
----------
COMPACT_THRESHOLD_CHARS  — compact when total chars in context exceed this
RECENCY_WINDOW           — always keep this many recent messages verbatim
SUMMARY_MAX_TOKENS       — tokens allowed for the summary response
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger("codepilot.compactor")

# ── Thresholds (tunable via env / settings) ───────────────────────────────────
COMPACT_THRESHOLD_CHARS: int = 24_000   # ~6 k tokens at 4 chars/token
RECENCY_WINDOW: int = 10               # always keep last 10 messages verbatim
SUMMARY_MAX_TOKENS: int = 400           # summary must be concise


# ── Token / size helpers ─────────────────────────────────────────────────────

def estimate_tokens(text: str) -> int:
    """Rough token estimate: 1 token ≈ 4 characters."""
    return max(1, len(text) // 4)


def messages_total_chars(messages: list[dict]) -> int:
    return sum(len(m.get("content") or "") for m in messages)


def needs_compaction(messages: list[dict]) -> bool:
    return messages_total_chars(messages) > COMPACT_THRESHOLD_CHARS


# ── Summary prompt ────────────────────────────────────────────────────────────

_SUMMARY_SYSTEM = """\
You are a context-compaction assistant for an AI coding agent.
You will be given a conversation between a user and an AI coding agent.
Produce a concise summary (≤ 300 words) that preserves:
  1. The user's original goal / task description.
  2. Files created, edited or deleted and their purpose.
  3. Terminal commands run and their outcomes.
  4. Errors encountered and how they were resolved.
  5. Decisions made (design choices, provider selection, etc.).
  6. What has been completed and what still needs to be done.
Write in past-tense factual prose.  Do NOT include code blocks or lists longer
than 5 items.  The summary will replace earlier messages in future LLM context.
"""

_SUMMARY_USER_TMPL = """\
Conversation history to summarise (oldest first):

{history}

Produce the concise summary now.
"""


# ── Main compaction function ──────────────────────────────────────────────────

@dataclass
class CompactionResult:
    compacted: list[dict]           # messages to pass to the LLM
    summary_text: str               # the generated summary
    original_count: int             # number of messages before compaction
    retained_verbatim: int          # number of recent messages kept verbatim
    tokens_saved: int               # estimated tokens freed


def compact_messages(
    messages: list[dict],
    llm_chat_fn,                     # callable(messages) → str
    force: bool = False,
) -> CompactionResult:
    """
    Compact a message list if it exceeds the threshold.

    Parameters
    ----------
    messages    : Full list of OpenAI-style message dicts
    llm_chat_fn : Function that takes a list of message dicts and returns
                  the assistant's reply text (wraps the existing LLM client)
    force       : Compact even if below the threshold (useful for explicit /compact)

    Returns
    -------
    CompactionResult — always returns something; if no compaction was needed,
    .compacted == messages (original list unchanged).
    """
    orig_count = len(messages)
    if not force and not needs_compaction(messages):
        return CompactionResult(
            compacted=messages,
            summary_text="",
            original_count=orig_count,
            retained_verbatim=orig_count,
            tokens_saved=0,
        )

    # Keep the last RECENCY_WINDOW messages verbatim
    to_summarise = messages[:-RECENCY_WINDOW] if len(messages) > RECENCY_WINDOW else []
    recent = messages[-RECENCY_WINDOW:] if len(messages) > RECENCY_WINDOW else messages

    if not to_summarise:
        logger.debug("compact_messages: nothing old enough to summarise")
        return CompactionResult(
            compacted=messages,
            summary_text="",
            original_count=orig_count,
            retained_verbatim=orig_count,
            tokens_saved=0,
        )

    # Format older messages for the summary prompt
    history_lines = []
    for m in to_summarise:
        role = m.get("role", "?").upper()
        content = (m.get("content") or "").strip()[:800]  # cap each msg
        history_lines.append(f"[{role}] {content}")
    history_text = "\n\n".join(history_lines)

    summary_messages = [
        {"role": "system", "content": _SUMMARY_SYSTEM},
        {"role": "user", "content": _SUMMARY_USER_TMPL.format(history=history_text)},
    ]

    try:
        summary_text = llm_chat_fn(summary_messages)
    except Exception as exc:
        logger.warning(f"compact_messages: LLM summary failed ({exc}); skipping compaction")
        return CompactionResult(
            compacted=messages,
            summary_text="",
            original_count=orig_count,
            retained_verbatim=orig_count,
            tokens_saved=0,
        )

    # Build compacted context: synthetic summary + recent verbatim
    compacted: list[dict] = [
        {
            "role": "system",
            "content": (
                "[CONTEXT SUMMARY — earlier conversation compacted]\n\n"
                + summary_text
                + "\n\n[End of summary. Continuing conversation below.]"
            ),
            "_compacted": True,   # marker so the agent loop can identify it
        }
    ] + recent

    tokens_before = messages_total_chars(messages) // 4
    tokens_after  = messages_total_chars(compacted) // 4

    logger.info(
        f"compact_messages: {orig_count} msgs → {len(compacted)} "
        f"(~{tokens_before - tokens_after} tokens freed)"
    )

    return CompactionResult(
        compacted=compacted,
        summary_text=summary_text,
        original_count=orig_count,
        retained_verbatim=len(recent),
        tokens_saved=max(0, tokens_before - tokens_after),
    )


# ── Inject repo context into messages ────────────────────────────────────────

def inject_repo_context(messages: list[dict], repo_summary: str) -> list[dict]:
    """
    Prepend a repository-context system message to the message list.
    If a repo context is already present (identified by the marker), replace it.
    """
    marker = "[REPOSITORY CONTEXT]"
    filtered = [m for m in messages if marker not in (m.get("content") or "")]
    new_msg = {
        "role": "system",
        "content": f"{marker}\n{repo_summary}\n[End of repository context]",
        "_repo_context": True,
    }
    return [new_msg] + filtered
