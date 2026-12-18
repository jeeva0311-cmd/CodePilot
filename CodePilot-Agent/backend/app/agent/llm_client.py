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
import base64
import json
import logging
import re
import threading
import time
import random
from typing import Optional, Callable

from app.config import settings
from app.agent.model_router import model_router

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
                max_retries=0,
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
        max_retries=1,          # reduced from 5 — daily TPD quota runs out fast
        model: Optional[str] = None,
    ) -> dict:
        from openai import APIConnectionError, AuthenticationError, RateLimitError, APIStatusError

        client = self._get()
        chosen_model = model or settings.GROQ_MODEL
        kwargs = {
            "model": chosen_model,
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
                model_router.mark_unhealthy("groq", "authentication failed", permanent=True)
                raise ValueError(
                    "Groq authentication failed — check your GROQ_API_KEY in Settings."
                ) from exc

            except RateLimitError as exc:
                last_err = exc
                raw = str(exc)
                if _is_permanent_quota(raw):
                    model_router.mark_unhealthy("groq", raw[:120], permanent=True)
                    raise ValueError(
                        "Groq account issue (billing/suspension). "
                        f"Check https://console.groq.com · Detail: {raw[:160]}"
                    ) from exc
                # Daily TPD exhausted → cooldown just this model (so lighter Groq models or Gemini can take over)
                if any(p in raw.lower() for p in ["tokens per day", "requests per day", "daily limit", "on_demand"]):
                    model_router.mark_unhealthy("groq", "daily quota exhausted", cooldown_secs=1800.0, model=chosen_model)
                    raise ValueError(f"Groq daily quota exhausted ({chosen_model}): {raw[:160]}") from exc
                if attempt >= max_retries:
                    model_router.mark_unhealthy("groq", "rate limited", cooldown_secs=60.0, model=chosen_model)
                    raise ValueError(
                        f"Groq rate-limited after {max_retries + 1} attempts. "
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
                    model_router.mark_unhealthy("groq", "connection error", cooldown_secs=60.0)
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
                    model_router.mark_unhealthy("groq", f"HTTP {exc.status_code}", cooldown_secs=60.0)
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
                "model": chosen_model,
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
            from google.genai import types
            self._client = genai.Client(
                api_key=settings.GEMINI_API_KEY,
                http_options=types.HttpOptions(timeout=45000),
            )
            logger.info(f"Gemini client ready — model={settings.GEMINI_MODEL}")
        return self._client

    def _convert_messages(self, messages: list[dict]) -> tuple[str, list]:
        """Convert OpenAI-format messages to Gemini Content objects.
        Returns (system_instruction, contents_list).

        - Concatenates all system-role messages so injected repo context and
          compaction summaries are preserved.
        - Encodes assistant tool_calls as Gemini FunctionCall parts and groups
          consecutive tool responses as Gemini FunctionResponse parts in a user turn.
        """
        from google.genai import types

        system_parts: list[str] = []
        contents: list = []
        pending_tool_parts: list = []

        def _flush_tool_parts():
            nonlocal pending_tool_parts
            if pending_tool_parts:
                contents.append(types.Content(role="user", parts=pending_tool_parts))
                pending_tool_parts = []

        for m in messages:
            role = m.get("role", "user")
            text = m.get("content") or ""
            if role == "system":
                if text.strip():
                    system_parts.append(text.strip())
            elif role == "tool":
                tool_name = m.get("name") or "tool"
                try:
                    parsed = json.loads(text) if isinstance(text, str) and text.strip().startswith("{") else {"result": text}
                    if not isinstance(parsed, dict):
                        parsed = {"result": parsed}
                except Exception:
                    parsed = {"result": text}
                pending_tool_parts.append(
                    types.Part.from_function_response(name=tool_name, response=parsed)
                )
            elif role == "user":
                _flush_tool_parts()
                contents.append(types.Content(role="user", parts=[types.Part.from_text(text=text)]))
            elif role == "assistant":
                _flush_tool_parts()
                parts: list = []
                if text:
                    parts.append(types.Part.from_text(text=text))
                for tc in m.get("tool_calls") or []:
                    fn = tc.get("function", {}) if isinstance(tc, dict) else {}
                    name = fn.get("name") or tc.get("name") or ""
                    raw_args = fn.get("arguments") if fn else tc.get("arguments", {})
                    if isinstance(raw_args, str):
                        try:
                            args = json.loads(raw_args) if raw_args.strip() else {}
                        except Exception:
                            args = {"raw": raw_args}
                    elif isinstance(raw_args, dict):
                        args = raw_args
                    else:
                        args = {}
                    if name:
                        sig_b64 = tc.get("_thought_signature") or tc.get("thought_signature")
                        if sig_b64 and isinstance(sig_b64, str):
                            try:
                                sig_bytes = base64.b64decode(sig_b64)
                            except Exception:
                                sig_bytes = b"skip_thought_signature_validator"
                        elif isinstance(sig_b64, bytes):
                            sig_bytes = sig_b64
                        else:
                            sig_bytes = b"skip_thought_signature_validator"
                        parts.append(
                            types.Part(
                                function_call=types.FunctionCall(name=name, args=args),
                                thought_signature=sig_bytes,
                            )
                        )
                if not parts:
                    parts.append(types.Part.from_text(text=""))
                contents.append(types.Content(role="model", parts=parts))

        _flush_tool_parts()
        system_instruction = "\n\n---\n\n".join(system_parts)
        if not contents and system_instruction:
            contents = [types.Content(role="user", parts=[types.Part.from_text(text=system_instruction)])]
            system_instruction = ""
        return system_instruction, contents

    @classmethod
    def _json_schema_to_gemini(cls, schema: dict):
        """Recursively convert an OpenAI/JSON Schema dict into a Gemini types.Schema
        without losing parameter types (INTEGER, NUMBER, BOOLEAN, ARRAY, OBJECT, enum, etc.).
        """
        from google.genai import types

        if not isinstance(schema, dict):
            return types.Schema(type=types.Type.STRING)

        type_map = {
            "string": types.Type.STRING,
            "integer": types.Type.INTEGER,
            "number": types.Type.NUMBER,
            "boolean": types.Type.BOOLEAN,
            "array": types.Type.ARRAY,
            "object": types.Type.OBJECT,
        }

        nullable = bool(schema.get("nullable", False))
        raw_type = schema.get("type")

        # Handle union / Optional via anyOf / oneOf or type list
        if not raw_type and ("anyOf" in schema or "oneOf" in schema):
            variants = schema.get("anyOf") or schema.get("oneOf") or []
            non_null = [v for v in variants if isinstance(v, dict) and v.get("type") != "null"]
            if len(non_null) < len(variants):
                nullable = True
            if non_null:
                merged = dict(non_null[0])
                if "description" in schema and "description" not in merged:
                    merged["description"] = schema["description"]
                converted = cls._json_schema_to_gemini(merged)
                if nullable:
                    converted.nullable = True
                return converted

        if isinstance(raw_type, list):
            non_null_types = [t for t in raw_type if t != "null"]
            if "null" in raw_type:
                nullable = True
            raw_type = non_null_types[0] if non_null_types else "string"

        g_type = type_map.get(str(raw_type or "string").lower(), types.Type.STRING)

        kwargs: dict = {"type": g_type}
        if schema.get("description"):
            kwargs["description"] = schema["description"]
        if nullable:
            kwargs["nullable"] = True
        if isinstance(schema.get("enum"), list) and schema["enum"]:
            kwargs["enum"] = [str(v) for v in schema["enum"]]
        for num_key in ("minimum", "maximum"):
            if num_key in schema and schema[num_key] is not None:
                kwargs[num_key] = schema[num_key]
        for int_key in ("min_length", "max_length", "min_items", "max_items"):
            camel = {"min_length": "minLength", "max_length": "maxLength", "min_items": "minItems", "max_items": "maxItems"}[int_key]
            val = schema.get(int_key, schema.get(camel))
            if val is not None:
                kwargs[int_key] = int(val)

        if g_type == types.Type.ARRAY:
            items_schema = schema.get("items")
            kwargs["items"] = cls._json_schema_to_gemini(items_schema) if isinstance(items_schema, dict) else types.Schema(type=types.Type.STRING)
        elif g_type == types.Type.OBJECT:
            props = schema.get("properties") or {}
            kwargs["properties"] = {
                k: cls._json_schema_to_gemini(v)
                for k, v in props.items()
            }
            if schema.get("required"):
                kwargs["required"] = list(schema["required"])

        return types.Schema(**kwargs)

    def _convert_tools(self, tools: list[dict]) -> list:
        """Convert OpenAI function-calling schemas to Gemini tool declarations."""
        from google.genai import types
        gemini_funcs = []
        for t in tools:
            fn = t.get("function", {}) if isinstance(t, dict) else {}
            params = fn.get("parameters") or {"type": "object", "properties": {}}
            if "type" not in params:
                params = {"type": "object", **params}
            gemini_schema = self._json_schema_to_gemini(params)
            gemini_funcs.append(
                types.FunctionDeclaration(
                    name=fn.get("name", ""),
                    description=fn.get("description", ""),
                    parameters=gemini_schema,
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
        max_retries=1,
        model: Optional[str] = None,
    ) -> dict:
        from google.genai import types
        import google.api_core.exceptions as gexc

        client = self._get()
        chosen_model = model or settings.GEMINI_MODEL
        system_instruction, contents = self._convert_messages(messages)
        gemini_tools = self._convert_tools(tools) if (tools and tool_choice != "none") else []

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
                    model=chosen_model,
                    contents=contents,
                    config=config,
                )

            except gexc.ResourceExhausted as exc:
                last_err = exc
                raw = str(exc)
                if _is_permanent_quota(raw):
                    model_router.mark_unhealthy("gemini", raw[:120], permanent=True)
                    raise ValueError(
                        "Gemini account quota permanently exhausted. "
                        "Check https://ai.google.dev/gemini-api/docs/rate-limits"
                    ) from exc
                if attempt >= max_retries:
                    model_router.mark_unhealthy("gemini", "rate limited", cooldown_secs=60.0, model=chosen_model)
                    raise ValueError(
                        f"Gemini rate-limited after {max_retries+1} attempts. "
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
                model_router.mark_unhealthy("gemini", "authentication failed", permanent=True)
                raise ValueError(
                    "Gemini authentication failed — check your GEMINI_API_KEY in Settings."
                ) from exc

            except gexc.ServiceUnavailable as exc:
                last_err = exc
                if attempt < max_retries:
                    time.sleep(_backoff(attempt))
                    continue
                model_router.mark_unhealthy("gemini", "service unavailable", cooldown_secs=45.0, model=chosen_model)
                raise ValueError("Gemini service unavailable — try again later.") from exc

            except Exception as exc:
                # Check for auth-related errors by message
                msg_text = str(exc).lower()
                if "api_key" in msg_text or "unauthorized" in msg_text or "403" in msg_text:
                    model_router.mark_unhealthy("gemini", "authentication failed", permanent=True)
                    raise ValueError(
                        "Gemini authentication failed — check your GEMINI_API_KEY in Settings."
                    ) from exc
                if "generaterequestsperday" in msg_text or "perday" in msg_text:
                    model_router.mark_unhealthy("gemini", "daily quota exhausted", cooldown_secs=1800.0, model=chosen_model)
                    raise ValueError(f"Gemini daily quota exhausted ({chosen_model}): {str(exc)[:160]}") from exc
                if "503" in msg_text or "504" in msg_text or "unavailable" in msg_text or "deadline_exceeded" in msg_text or "timed out" in msg_text or "timeout" in msg_text:
                    model_router.mark_unhealthy("gemini", msg_text[:120], cooldown_secs=45.0, model=chosen_model)
                    raise ConnectionError(f"Gemini transient timeout/unavailability ({chosen_model}): {exc}") from exc
                if attempt < max_retries and ("429" in msg_text or "quota" in msg_text or "rate" in msg_text):
                    wait = _backoff(attempt)
                    if on_waiting:
                        on_waiting(f"Gemini rate-limited — waiting {wait:.0f}s…")
                    time.sleep(wait)
                    last_err = exc
                    continue
                if "429" in msg_text or "quota" in msg_text or "rate" in msg_text or "resource_exhausted" in msg_text:
                    model_router.mark_unhealthy("gemini", msg_text[:120], cooldown_secs=60.0, model=chosen_model)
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
                        sig = getattr(part, "thought_signature", None)
                        tc_item = {
                            "id": f"gemini_{fc.name}_{int(time.time()*1000)}",
                            "name": fc.name,
                            "arguments": args,
                        }
                        if isinstance(sig, (bytes, bytearray)) and sig:
                            tc_item["thought_signature"] = base64.b64encode(bytes(sig)).decode("ascii")
                        elif isinstance(sig, str) and sig:
                            tc_item["thought_signature"] = sig
                        tool_calls.append(tc_item)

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
                "model": chosen_model,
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
        """Force both underlying clients to reconnect and clear provider health cooldowns."""
        global _GROQ_QUOTA_DEAD
        with _QUOTA_LOCK:
            _GROQ_QUOTA_DEAD = False
        model_router.reset()
        self._groq.reset()
        self._gemini.reset()

    def _client_for(self, provider: str):
        return self._gemini if provider == "gemini" else self._groq

    def _backend(self):
        global _GROQ_QUOTA_DEAD
        if settings.ACTIVE_PROVIDER == "gemini" or _GROQ_QUOTA_DEAD:
            return self._gemini
        return self._groq

    def _dispatch_with_fallback(
        self,
        messages: list[dict],
        tools=None,
        tool_choice: str = "auto",
        temperature=None,
        max_tokens=None,
        on_waiting: Optional[Callable[[str], None]] = None,
        task_type: str = "chat",
        model: Optional[str] = None,
        provider: Optional[str] = None,
    ) -> dict:
        candidates = model_router.resolve_candidates(
            task_type=task_type,
            preferred_provider=provider,
            explicit_model=model,
        )
        last_exc: Optional[Exception] = None
        for idx, (prov, mdl) in enumerate(candidates):
            backend = self._client_for(prov)
            try:
                return backend.chat(
                    messages,
                    tools=tools,
                    tool_choice=tool_choice,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    on_waiting=on_waiting,
                    model=mdl,
                )
            except (ValueError, ConnectionError, TimeoutError, OSError) as exc:
                last_exc = exc
                logger.warning(f"Candidate ({prov}, {mdl}) failed for task_type={task_type}: {exc}")
                if idx + 1 < len(candidates):
                    next_prov, next_mdl = candidates[idx + 1]
                    if on_waiting:
                        on_waiting(f"Switching from {prov}/{mdl} to {next_prov}/{next_mdl}…")
                continue
        if last_exc is not None:
            raise last_exc
        raise ValueError("No LLM providers available.")

    def chat(
        self,
        messages: list[dict],
        tools=None,
        tool_choice: str = "auto",
        temperature=None,
        max_tokens=None,
        bypass_semaphore: bool = False,
        on_waiting: Optional[Callable[[str], None]] = None,
        task_type: str = "chat",
        model: Optional[str] = None,
        provider: Optional[str] = None,
    ) -> dict:
        """
        Unified chat call with task-specific model routing and intelligent fallback.
        bypass_semaphore=True skips the concurrency gate (use for tiny classifier calls).
        """
        if bypass_semaphore:
            return self._dispatch_with_fallback(
                messages, tools, tool_choice, temperature, max_tokens,
                on_waiting=on_waiting, task_type=task_type, model=model, provider=provider,
            )

        acquired = _SEMAPHORE.acquire(timeout=_QUEUE_TIMEOUT)
        if not acquired:
            raise ValueError(
                "Request queue full — too many concurrent tasks. "
                "Wait for the current task to finish."
            )
        try:
            return self._dispatch_with_fallback(
                messages, tools, tool_choice, temperature, max_tokens,
                on_waiting=on_waiting, task_type=task_type, model=model, provider=provider,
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
        configs = {
            "groq": (settings.GROQ_API_KEY, "your-groq-key-here", "GROQ_API_KEY", self._groq, ("openai/gpt-oss-20b", "qwen/qwen3.8-27b")),
            "gemini": (settings.GEMINI_API_KEY, "your-gemini-key-here", "GEMINI_API_KEY", self._gemini, ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite")),
        }
        if provider not in configs:
            return {"status": "error", "message": f"Unknown provider: {provider}"}

        api_key, placeholder, env_name, backend, reserves = configs[provider]
        if not api_key or api_key == placeholder:
            return {"status": "not_configured", "message": f"{env_name} is not set."}

        backend.reset()
        models_to_try = list(dict.fromkeys([model_router.default_model_for(provider), *reserves]))
        last_exc = None
        for m in models_to_try:
            if not m:
                continue
            try:
                backend.chat([{"role": "user", "content": "Reply with the single word: OK"}], max_tokens=32, model=m)
                return {"status": "connected", "model": m, "provider": provider}
            except Exception as exc:
                last_exc = exc
        return {"status": "error", "message": str(last_exc), "provider": provider}


llm_client = LLMClient()
_gemini_instance = llm_client._gemini
# Module-level fallback used by _GroqClient when daily quota is exhausted
_GEMINI_FALLBACK = llm_client._gemini
