"""
Context compaction for CodePilot Agent.

Purpose
-------
When an ongoing conversation grows close to the model's context window,
naively truncating it loses critical information (the user's original goal,
completed file changes, pending tasks, etc.). This module implements a
safe compaction strategy:

1. Estimate current context size in tokens (1 token ≈ 4 chars), including tool calls.
2. Preserve pinned repository context and the most recent messages verbatim without
   ever splitting an assistant(tool_calls) message from its tool response messages.
3. Summarise older messages via an LLM call that preserves goals, files, commands,
   errors, decisions, and remaining work.
4. Store both the summary AND original messages in the DB so full history remains
   accessible.
5. Inject the summary as a synthetic system message at the head of compacted context
   (after any pinned repository context).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Callable

logger = logging.getLogger("codepilot.compactor")

# ── Thresholds (tunable via env / settings) ───────────────────────────────────
COMPACT_THRESHOLD_CHARS: int = 24_000   # ~6k tokens at 4 chars/token
RECENCY_WINDOW: int = 10                # keep up to last 10 messages verbatim
SUMMARY_MAX_TOKENS: int = 400           # summary must be concise


# ── Helpers ───────────────────────────────────────────────────────────────────

def is_repo_context_message(msg: dict) -> bool:
    return bool(msg.get("_repo_context")) or "[REPOSITORY CONTEXT]" in (msg.get("content") or "")


def is_compacted_summary_message(msg: dict) -> bool:
    return bool(msg.get("_compacted")) or "[CONTEXT SUMMARY" in (msg.get("content") or "")


def sanitize_message(msg: dict) -> dict:
    """Return a clean OpenAI-compatible message dict without internal metadata keys."""
    clean = {k: v for k, v in msg.items() if not str(k).startswith("_")}
    if clean.get("tool_calls"):
        sanitized_tcs = []
        for tc in clean["tool_calls"]:
            if isinstance(tc, dict):
                tc_copy = {k: v for k, v in tc.items() if not str(k).startswith("_") and k != "thought_signature"}
                sanitized_tcs.append(tc_copy)
            else:
                sanitized_tcs.append(tc)
        clean["tool_calls"] = sanitized_tcs
    return clean


def estimate_tokens(text: str) -> int:
    """Rough token estimate: 1 token ≈ 4 characters."""
    return max(1, len(text) // 4)


def _message_char_len(m: dict) -> int:
    total = len(m.get("content") or "")
    total += len(m.get("name") or "")
    if m.get("tool_calls"):
        try:
            total += len(json.dumps(m["tool_calls"], default=str))
        except Exception:
            total += len(str(m["tool_calls"]))
    return total


def messages_total_chars(messages: list[dict]) -> int:
    return sum(_message_char_len(m) for m in messages)


def needs_compaction(messages: list[dict]) -> bool:
    return messages_total_chars(messages) > COMPACT_THRESHOLD_CHARS


def _format_message_for_summary(m: dict) -> str:
    role = m.get("role", "?").upper()
    content = (m.get("content") or "").strip()
    parts: list[str] = []

    if role == "TOOL":
        tname = m.get("name") or "tool"
        parts.append(f"[TOOL {tname}] {content[:800]}")
    else:
        if content:
            parts.append(f"[{role}] {content[:800]}")
        if m.get("tool_calls"):
            tc_summaries = []
            for tc in m["tool_calls"]:
                fn = tc.get("function", {}) if isinstance(tc, dict) else {}
                name = fn.get("name") or tc.get("name") or "unknown"
                raw_args = fn.get("arguments") or tc.get("arguments") or ""
                if not isinstance(raw_args, str):
                    raw_args = json.dumps(raw_args, default=str)
                tc_summaries.append(f"{name}({raw_args[:200]})")
            parts.append(f"[{role} TOOL_CALLS] " + "; ".join(tc_summaries))

    return "\n".join(parts) if parts else f"[{role}] (empty)"


def _find_safe_split(conv_msgs: list[dict], force: bool, over_budget: bool) -> int:
    """
    Choose an index `split_idx` such that `conv_msgs[:split_idx]` is summarised
    and `conv_msgs[split_idx:]` is kept verbatim, NEVER starting `recent` on
    an orphaned `role == 'tool'` message.

    Returns 0 if no safe split exists.
    """
    n = len(conv_msgs)
    if n <= 1:
        return 0

    if n > RECENCY_WINDOW:
        target_split = n - RECENCY_WINDOW
    elif force or over_budget:
        # Adaptively shrink recency window when forced or when few messages are huge
        keep = 2 if n > 2 else 1
        target_split = n - keep
    else:
        return 0

    # Walk backward so we don't start `recent` on a `tool` message
    split_idx = target_split
    while split_idx > 0 and conv_msgs[split_idx].get("role") == "tool":
        split_idx -= 1

    if split_idx > 0:
        return split_idx

    # Walking backward hit 0 (e.g., index 0..target_split is one tool chain).
    # Walk forward past the tool chain instead so we still summarise earlier turns.
    forward = target_split
    while forward < n and conv_msgs[forward].get("role") == "tool":
        forward += 1
    if 0 < forward < n:
        return forward

    return 0


# ── Summary prompt ────────────────────────────────────────────────────────────

_SUMMARY_SYSTEM = """\
You are a context-compaction assistant for an AI coding agent.
You will be given a conversation between a user and an AI coding agent.
Produce a concise summary (<= 300 words) that preserves:
  1. The user's original goal / task description.
  2. Files created, edited, moved, or deleted and their purpose.
  3. Terminal commands and tests run and their outcomes.
  4. Errors encountered and how they were resolved.
  5. Decisions made (design choices, provider selection, etc.).
  6. What has been completed and what still needs to be done.
Write in past-tense factual prose. Do NOT include code blocks or lists longer
than 5 items. The summary will replace earlier messages in future LLM context.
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
    llm_chat_fn: Callable[[list[dict]], str],
    force: bool = False,
) -> CompactionResult:
    """
    Compact a message list if it exceeds the threshold (or if force=True).
    Preserves pinned repository context and tool-call/tool-result pairing.
    """
    orig_count = len(messages)
    over_budget = needs_compaction(messages)
    if not force and not over_budget:
        return CompactionResult(
            compacted=messages,
            summary_text="",
            original_count=orig_count,
            retained_verbatim=orig_count,
            tokens_saved=0,
        )

    # Separate pinned repository context so it is never lost or summarised away
    pinned_repo = [m for m in messages if is_repo_context_message(m)]
    conv_msgs = [m for m in messages if not is_repo_context_message(m)]

    split_idx = _find_safe_split(conv_msgs, force=force, over_budget=over_budget)
    if split_idx <= 0:
        logger.debug("compact_messages: nothing old enough or safe to summarise")
        return CompactionResult(
            compacted=messages,
            summary_text="",
            original_count=orig_count,
            retained_verbatim=orig_count,
            tokens_saved=0,
        )

    to_summarise = conv_msgs[:split_idx]
    recent = conv_msgs[split_idx:]

    history_lines = [_format_message_for_summary(m) for m in to_summarise]
    history_text = "\n\n".join(history_lines)

    summary_messages = [
        {"role": "system", "content": _SUMMARY_SYSTEM},
        {"role": "user", "content": _SUMMARY_USER_TMPL.format(history=history_text)},
    ]

    try:
        summary_text = (llm_chat_fn(summary_messages) or "").strip()
    except Exception as exc:
        logger.warning(f"compact_messages: LLM summary failed ({exc}); skipping compaction")
        return CompactionResult(
            compacted=messages,
            summary_text="",
            original_count=orig_count,
            retained_verbatim=orig_count,
            tokens_saved=0,
        )

    if not summary_text:
        logger.warning("compact_messages: LLM returned empty summary; skipping compaction")
        return CompactionResult(
            compacted=messages,
            summary_text="",
            original_count=orig_count,
            retained_verbatim=orig_count,
            tokens_saved=0,
        )

    summary_msg = {
        "role": "system",
        "content": (
            "[CONTEXT SUMMARY — earlier conversation compacted]\n\n"
            + summary_text
            + "\n\n[End of summary. Continuing conversation below.]"
        ),
        "_compacted": True,
    }

    compacted: list[dict] = pinned_repo + [summary_msg] + recent

    tokens_before = messages_total_chars(messages) // 4
    tokens_after = messages_total_chars(compacted) // 4
    tokens_saved = max(0, tokens_before - tokens_after)

    logger.info(
        f"compact_messages: {orig_count} msgs → {len(compacted)} "
        f"(~{tokens_saved} tokens freed)"
    )

    return CompactionResult(
        compacted=compacted,
        summary_text=summary_text,
        original_count=orig_count,
        retained_verbatim=len(recent),
        tokens_saved=tokens_saved,
    )


# ── Active history reconstruction across persisted compaction summaries ────────

def extract_active_history_rows(rows: list) -> list:
    """
    Reconstruct active conversation rows starting from the latest persisted
    compaction summary, INCLUDING any recent verbatim rows that were retained at
    compaction time (`metadata_json.retained_ids`) even though their `created_at`
    precedes the newly appended compaction summary row.
    """
    if not rows:
        return []
    start_idx = None
    for idx in range(len(rows) - 1, -1, -1):
        m = rows[idx]
        if getattr(m, "message_type", None) == "compaction_summary" or (
            getattr(m, "role", None) == "system" and "[CONTEXT SUMMARY" in (getattr(m, "content", None) or "")
        ):
            start_idx = idx
            break
    if start_idx is None:
        return list(rows)

    summary_row = rows[start_idx]
    retained_ids: set[str] = set()
    raw_meta = getattr(summary_row, "metadata_json", None) or "{}"
    try:
        meta = json.loads(raw_meta) if isinstance(raw_meta, str) else (raw_meta or {})
        retained_ids = {str(rid) for rid in (meta.get("retained_ids") or []) if rid}
    except Exception:
        retained_ids = set()

    retained_before = (
        [r for r in rows[:start_idx] if str(getattr(r, "id", "")) in retained_ids]
        if retained_ids
        else []
    )
    return [summary_row] + retained_before + list(rows[start_idx + 1 :])


# ── Inject repo context into messages ────────────────────────────────────────

def inject_repo_context(messages: list[dict], repo_summary: str) -> list[dict]:
    """
    Prepend a repository-context system message to the message list.
    If a repo context is already present (identified by the marker), replace it.
    """
    marker = "[REPOSITORY CONTEXT]"
    filtered = [m for m in messages if not is_repo_context_message(m)]
    new_msg = {
        "role": "system",
        "content": f"{marker}\n{repo_summary}\n[End of repository context]",
        "_repo_context": True,
    }
    return [new_msg] + filtered
