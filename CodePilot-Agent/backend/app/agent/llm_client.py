"""
LLM client — dual-provider: Groq (OpenAI-compatible) and Google Gemini.

Groq path:  OpenAI SDK  → https://api.groq.com/openai/v1
Gemini path: google-genai SDK → Gemini API

Shared features:
  - Semaphore(2): at most 2 concurrent LLM calls to prevent 429 cascades
  - Intent-classification calls bypass the semaphore (5-token, non-blocking)
  - Reads Retry-After header when present
  - Distinguishes transient 429s (RPM/TPM window) from permanent quota
  - AUTO-FALLBACK: when Groq daily TPD is exhausted → switches to Gemini for the session
  - on_waiting(msg) callback so the agent loop can emit SSE status events
  - Exponential backoff with ±25% jitter as fallback
  - 5xx retries for both providers
"""
import json
import logging
import re
import threading
import time
import random
from typing import Optional, Callable

from app.config import settings

logger = logging.getLogger("codepilot.llm")

# ── Concurrency ────────────────────────────────────────────────────────────────
_SEMAPHORE = threading.Semaphore(2)
_QUEUE_TIMEOUT = 120.0

# Session-level Groq quota exhaustion flag — once set, all calls go to Gemini
_GROQ_QUOTA_DEAD = False
_QUOTA_LOCK = threading.Lock()
# Forward reference — will be assigned at module bottom after _GeminiClient is instantiated
_GEMINI_FALLBACK = None  # type: ignore

# Error signatures
_PERMANENT_QUOTA_MSGS = [
    "account has been suspended",
    "billing",
    "payment",
    "deactivated",
    "insufficient_quota",
    "account_deactivated",
]
_WINDOW_QUOTA_MSGS = [
    "tokens per day",
    "requests per day",
    "daily limit",
    "rate limit reached for model",
    "on_demand",
    "quota exceeded",
    "resource_exhausted",
]


def _is_permanent_quota(msg: str) -> bool:
    ml = msg.lower()
    if any(w in ml for w in _WINDOW_QUOTA_MSGS):
        return False
    return any(p in ml for p in _PERMANENT_QUOTA_MSGS)


def _backoff(attempt: int) -> float:
    base = min(2 ** attempt * 3, 60)
    return base * (0.75 + random.random() * 0.5)


def _retry_after_secs(exc) -> Optional[float]:
    """Read Retry-After header from openai-sdk or httpx response."""
    try:
        response = getattr(exc, "response", None)
        if response and hasattr(response, "headers"):
            ra = response.headers.get("retry-after") or response.headers.get("x-ratelimit-reset-requests")
            if ra:
                ra = str(ra).strip()
                m = re.match(r"(?:(\d+)m)?(?:(\d+(?:\.\d+)?)s)?", ra)
                if m:
                    total = int(m.group(1) or 0) * 60 + float(m.group(2) or 0)
                    if total > 0:
                        return min(total, 90.0)
                try:
                    return min(float(ra), 90.0)
                except ValueError:
                    pass
    except Exception:
        pass
    return None


# ══════════════════════════════════════════════════════════════════════════════
#  GROQ CLIENT  (OpenAI SDK)
# ══════════════════════════════════════════════════════════════════════════════
class _GroqClient:
    def __init__(self):
        self._client = None

    def reset(self):
        self._client = None

    def _get(self):
        if self._client is None:
            from openai import OpenAI
            self._client = OpenAI(
                api_key=settings.GROQ_API_KEY,
                base_url=settings.GROQ_BASE_URL,
            )
            logger.info(f"Groq client ready — model={settings.GROQ_MODEL}")
        return self._client

    def chat(
        self,
        messages: list[dict],
        tools=None,
        tool_choice="auto",
        temperature=None,
        max_tokens=None,
        on_waiting=None,
        max_retries=2,          # reduced from 5 — daily TPD quota runs out fast
    ) -> dict:
        from openai import APIConnectionError, AuthenticationError, RateLimitError, APIStatusError

        client = self._get()
        kwargs = {
            "model": settings.GROQ_MODEL,
            "messages": messages,
            "temperature": temperature if temperature is not None else settings.OPENAI_TEMPERATURE,
            "max_tokens": max_tokens if max_tokens is not None else settings.OPENAI_MAX_TOKENS,
        }
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = tool_choice

        last_err = None
        for attempt in range(max_retries + 1):
            try:
                response = client.chat.completions.create(**kwargs)

            except AuthenticationError as exc:
                raise ValueError(
                    "Groq authentication failed — check your GROQ_API_KEY in Settings."
                ) from exc

            except RateLimitError as exc:
                last_err = exc
                raw = str(exc)
                if _is_permanent_quota(raw):
                    raise ValueError(
                        "Groq account issue (billing/suspension). "
                        f"Check https://console.groq.com · Detail: {raw[:160]}"
                    ) from exc
                # Daily TPD exhausted → switch to Gemini for this session
                if any(p in raw.lower() for p in ["tokens per day", "requests per day", "daily limit", "on_demand"]):
                    global _GROQ_QUOTA_DEAD
                    with _QUOTA_LOCK:
                        _GROQ_QUOTA_DEAD = True
                    logger.warning("Groq daily quota exhausted — auto-switching to Gemini for this session")
                    if on_waiting:
                        on_waiting("Groq daily quota exhausted — switching to Gemini automatically…")
                    # Use module-level fallback instance (set at bottom of this file)
                    if _GEMINI_FALLBACK is not None:
                        return _GEMINI_FALLBACK.chat(messages, tools, tool_choice, temperature, max_tokens, on_waiting=on_waiting)
                    raise ValueError("Groq daily quota exhausted and Gemini fallback not initialised.")
                if attempt >= max_retries:
                    raise ValueError(
                        f"Groq rate-limited after {max_retries + 1} attempts. "
                        "If daily TPD is exhausted, quota resets at midnight UTC. "
                        "Consider switching to Gemini in Settings. "
                        f"Detail: {raw[:120]}"
                    ) from exc
                wait = _retry_after_secs(exc) or _backoff(attempt)
                msg = f"Groq rate-limited (attempt {attempt+1}/{max_retries+1}) — waiting {wait:.0f}s…"
                logger.warning(msg)
                if on_waiting:
                    on_waiting(msg)
                time.sleep(wait)
                continue

            except APIConnectionError as exc:
                last_err = exc
                if attempt >= max_retries:
                    raise ConnectionError(
                        "Cannot reach Groq API — check internet connection."
                    ) from exc
                time.sleep(_backoff(attempt))
                continue

            except APIStatusError as exc:
                msg_txt = exc.message or ""
                # Malformed tool-call JSON — retry immediately
                if exc.status_code == 400 and (
                    "tool_use_failed" in msg_txt or "Failed to parse tool call" in msg_txt
                ):
                    last_err = exc
                    if attempt < max_retries:
                        continue
                    raise ValueError(f"Groq malformed tool call (repeated): {msg_txt[:160]}") from exc
                if exc.status_code >= 500:
                    last_err = exc
                    if attempt < max_retries:
                        time.sleep(_backoff(attempt))
                        continue
                raise ValueError(f"Groq API error {exc.status_code}: {exc.message}") from exc

            except Exception as exc:
                raise ValueError(f"Groq unexpected error: {exc}") from exc

            # Success
            choice = response.choices[0]
            msg = choice.message
            tool_calls = []
            if msg.tool_calls:
                for tc in msg.tool_calls:
                    try:
                        args = json.loads(tc.function.arguments)
                    except json.JSONDecodeError:
                        args = {"raw": tc.function.arguments}
                    tool_calls.append({"id": tc.id, "name": tc.function.name, "arguments": args})
            usage = {}
            if response.usage:
                usage = {
                    "prompt_tokens": response.usage.prompt_tokens,
                    "completion_tokens": response.usage.completion_tokens,
                }
            return {
                "content": msg.content,
                "tool_calls": tool_calls,
                "finish_reason": choice.finish_reason,
                "usage": usage,
                "provider": "groq",
            }

        raise ValueError(f"Groq: all {max_retries+1} attempts exhausted. Last: {last_err}")


# ══════════════════════════════════════════════════════════════════════════════
#  GEMINI CLIENT  (google-genai SDK)
# ══════════════════════════════════════════════════════════════════════════════
class _GeminiClient:
    def __init__(self):
        self._client = None

    def reset(self):
        self._client = None

    def _get(self):
        if self._client is None:
            from google import genai
            self._client = genai.Client(api_key=settings.GEMINI_API_KEY)
            logger.info(f"Gemini client ready — model={settings.GEMINI_MODEL}")
        return self._client

    def _convert_messages(self, messages: list[dict]) -> tuple[str, list]:
        """Convert OpenAI-format messages to Gemini format.
        Returns (system_instruction, contents_list).
        """
        system = ""
        contents = []
        for m in messages:
            role = m.get("role", "user")
            text = m.get("content") or ""
            if role == "system":
                system = text
            elif role == "user":
                contents.append({"role": "user", "parts": [{"text": text}]})
            elif role == "assistant":
                contents.append({"role": "model", "parts": [{"text": text}]})
            elif role == "tool":
                # Represent tool results as model turns for Gemini
                contents.append({"role": "user", "parts": [{"text": f"[Tool result]\n{text}"}]})
        return system, contents

    def _convert_tools(self, tools: list[dict]) -> list:
        """Convert OpenAI function-calling schemas to Gemini tool declarations."""
        from google.genai import types
        gemini_funcs = []
        for t in tools:
            fn = t.get("function", {})
            params = fn.get("parameters", {})
            gemini_funcs.append(
                types.FunctionDeclaration(
                    name=fn.get("name", ""),
                    description=fn.get("description", ""),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            k: types.Schema(
                                type=types.Type.STRING,
                                description=v.get("description", ""),
                            )
                            for k, v in params.get("properties", {}).items()
                        },
                        required=params.get("required", []),
                    ),
                )
            )
        return [types.Tool(function_declarations=gemini_funcs)] if gemini_funcs else []

    def chat(
        self,
        messages: list[dict],
        tools=None,
        tool_choice="auto",
        temperature=None,
        max_tokens=None,
        on_waiting=None,
        max_retries=4,
    ) -> dict:
        from google.genai import types
        import google.api_core.exceptions as gexc

        client = self._get()
        system_instruction, contents = self._convert_messages(messages)
        gemini_tools = self._convert_tools(tools) if tools else []

        config_kwargs = {
            "temperature": temperature if temperature is not None else settings.OPENAI_TEMPERATURE,
            "max_output_tokens": max_tokens if max_tokens is not None else settings.OPENAI_MAX_TOKENS,
        }
        if system_instruction:
            config_kwargs["system_instruction"] = system_instruction
        if gemini_tools:
            config_kwargs["tools"] = gemini_tools

        config = types.GenerateContentConfig(**config_kwargs)

        last_err = None
        for attempt in range(max_retries + 1):
            try:
                response = client.models.generate_content(
                    model=settings.GEMINI_MODEL,
                    contents=contents,
                    config=config,
                )

            except gexc.ResourceExhausted as exc:
                last_err = exc
                raw = str(exc)
                if _is_permanent_quota(raw):
                    raise ValueError(
                        "Gemini account quota permanently exhausted. "
                        "Check https://ai.google.dev/gemini-api/docs/rate-limits"
                    ) from exc
                if attempt >= max_retries:
                    raise ValueError(
                        f"Gemini rate-limited after {max_retries+1} attempts. "
                        "Daily quota may be exhausted — try again later or switch to Groq. "
                        f"Detail: {raw[:120]}"
                    ) from exc
                wait = _backoff(attempt)
                msg = f"Gemini rate-limited (attempt {attempt+1}/{max_retries+1}) — waiting {wait:.0f}s…"
                logger.warning(msg)
                if on_waiting:
                    on_waiting(msg)
                time.sleep(wait)
                continue

            except gexc.Unauthenticated as exc:
                raise ValueError(
                    "Gemini authentication failed — check your GEMINI_API_KEY in Settings."
                ) from exc

            except gexc.ServiceUnavailable as exc:
                last_err = exc
                if attempt < max_retries:
                    time.sleep(_backoff(attempt))
                    continue
                raise ValueError("Gemini service unavailable — try again later.") from exc

            except Exception as exc:
                # Check for auth-related errors by message
                msg_text = str(exc).lower()
                if "api_key" in msg_text or "unauthorized" in msg_text or "403" in msg_text:
                    raise ValueError(
                        "Gemini authentication failed — check your GEMINI_API_KEY in Settings."
                    ) from exc
                if attempt < max_retries and ("429" in msg_text or "quota" in msg_text or "rate" in msg_text):
                    wait = _backoff(attempt)
                    if on_waiting:
                        on_waiting(f"Gemini rate-limited — waiting {wait:.0f}s…")
                    time.sleep(wait)
                    last_err = exc
                    continue
                raise ValueError(f"Gemini unexpected error: {exc}") from exc

            # ── Parse Gemini response ──────────────────────────────────────────
            content_text = None
            tool_calls = []

            if response.candidates:
                candidate = response.candidates[0]
                # content may be None on some responses — guard both
                parts = (candidate.content.parts if (candidate.content and candidate.content.parts) else []) or []
                for part in parts:
                    if hasattr(part, "text") and part.text:
                        content_text = (content_text or "") + part.text
                    elif hasattr(part, "function_call") and part.function_call:
                        fc = part.function_call
                        args = {}
                        if hasattr(fc, "args") and fc.args:
                            args = dict(fc.args)
                        tool_calls.append({
                            "id": f"gemini_{fc.name}_{int(time.time()*1000)}",
                            "name": fc.name,
                            "arguments": args,
                        })

            # Fallback: if candidates exist but no text, try response.text
            if not content_text and getattr(response, "text", None):
                content_text = response.text

            finish = "stop"
            if response.candidates and response.candidates[0].finish_reason:
                finish = str(response.candidates[0].finish_reason).lower().replace("finishreason.", "")

            usage = {}
            if response.usage_metadata:
                usage = {
                    "prompt_tokens": getattr(response.usage_metadata, "prompt_token_count", 0),
                    "completion_tokens": getattr(response.usage_metadata, "candidates_token_count", 0),
                }

            return {
                "content": content_text,
                "tool_calls": tool_calls,
                "finish_reason": finish,
                "usage": usage,
                "provider": "gemini",
            }

        raise ValueError(f"Gemini: all {max_retries+1} attempts exhausted. Last: {last_err}")


# ══════════════════════════════════════════════════════════════════════════════
#  UNIFIED LLM CLIENT
# ══════════════════════════════════════════════════════════════════════════════
class LLMClient:
    """
    Routes calls to the active provider (Groq or Gemini).
    Thread-safe via semaphore. Intent-classification calls bypass the semaphore.
    """

    def __init__(self):
        self._groq = _GroqClient()
        self._gemini = _GeminiClient()

    def reset(self):
        """Force both underlying clients to reconnect."""
        self._groq.reset()
        self._gemini.reset()

    def _backend(self):
        global _GROQ_QUOTA_DEAD
        if settings.ACTIVE_PROVIDER == "gemini" or _GROQ_QUOTA_DEAD:
            return self._gemini
        return self._groq

    def chat(
        self,
        messages: list[dict],
        tools=None,
        tool_choice: str = "auto",
        temperature=None,
        max_tokens=None,
        bypass_semaphore: bool = False,
        on_waiting: Optional[Callable[[str], None]] = None,
    ) -> dict:
        """
        Unified chat call. Routes to Groq or Gemini based on ACTIVE_PROVIDER.
        bypass_semaphore=True skips the concurrency gate (use for tiny classifier calls).
        """
        if bypass_semaphore:
            return self._backend().chat(
                messages, tools, tool_choice, temperature, max_tokens, on_waiting=on_waiting
            )

        acquired = _SEMAPHORE.acquire(timeout=_QUEUE_TIMEOUT)
        if not acquired:
            raise ValueError(
                "Request queue full — too many concurrent tasks. "
                "Wait for the current task to finish."
            )
        try:
            return self._backend().chat(
                messages, tools, tool_choice, temperature, max_tokens, on_waiting=on_waiting
            )
        finally:
            _SEMAPHORE.release()

    async def test_connection(self) -> bool:
        import asyncio
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, self._test_sync)

    def _test_sync(self) -> bool:
        result = self.chat(
            messages=[{"role": "user", "content": "Reply with the single word: OK"}],
            max_tokens=10,
            bypass_semaphore=True,
        )
        return (
            result.get("finish_reason") in ("stop", "end_turn", "length", "eos_token", "1")
            or bool(result.get("content"))
        )

    def test_provider(self, provider: str) -> dict:
        """Test a specific provider regardless of ACTIVE_PROVIDER setting."""
        if provider == "groq":
            if not settings.GROQ_API_KEY or settings.GROQ_API_KEY == "your-groq-key-here":
                return {"status": "not_configured", "message": "GROQ_API_KEY is not set."}
            self._groq.reset()
            try:
                result = self._groq.chat(
                    [{"role": "user", "content": "Reply with the single word: OK"}],
                    max_tokens=10,
                )
                return {"status": "connected", "model": settings.GROQ_MODEL, "provider": "groq"}
            except Exception as exc:
                return {"status": "error", "message": str(exc), "provider": "groq"}

        elif provider == "gemini":
            if not settings.GEMINI_API_KEY or settings.GEMINI_API_KEY == "your-gemini-key-here":
                return {"status": "not_configured", "message": "GEMINI_API_KEY is not set."}
            self._gemini.reset()
            try:
                result = self._gemini.chat(
                    [{"role": "user", "content": "Reply with the single word: OK"}],
                    max_tokens=10,
                )
                return {"status": "connected", "model": settings.GEMINI_MODEL, "provider": "gemini"}
            except Exception as exc:
                return {"status": "error", "message": str(exc), "provider": "gemini"}

        return {"status": "error", "message": f"Unknown provider: {provider}"}


llm_client = LLMClient()
_gemini_instance = llm_client._gemini
# Module-level fallback used by _GroqClient when daily quota is exhausted
_GEMINI_FALLBACK = llm_client._gemini
