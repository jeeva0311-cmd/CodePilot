"""
LLM client for ForgeFlow AI — dual-provider with auto-fallback.

Providers:
  primary  — OpenAI-compatible (Groq by default, env OPENAI_*)
  fallback — Google Gemini native HTTP (env GEMINI_API_KEY, GEMINI_MODEL)

Quota management:
  - Semaphore(1): only 1 concurrent call (6 sequential agents)
  - Reads Retry-After header
  - On daily TPD exhaustion → switches to Gemini fallback for the session
  - Max 2 retries per call
"""
import json
import logging
import re
import threading
import time
import random
import urllib.request
import urllib.error
from typing import Optional

from openai import OpenAI, APIConnectionError, AuthenticationError, RateLimitError, APIStatusError

from app.factory.config import settings
from app.agent.model_router import model_router, TASK_MODEL_PROFILES

logger = logging.getLogger("forgeflow.llm")

_SEMAPHORE = threading.Semaphore(1)

# Set to True when Groq daily quota is exhausted — stays True for the session
_GROQ_QUOTA_DEAD = False
_QUOTA_LOCK = threading.Lock()

_DAILY_QUOTA_MSGS = [
    "tokens per day", "requests per day", "daily limit",
    "rate limit reached for model", "on_demand",
]


def _is_daily_quota(msg: str) -> bool:
    ml = msg.lower()
    return any(p in ml for p in _DAILY_QUOTA_MSGS)


def _retry_after_secs(exc) -> Optional[float]:
    try:
        resp = getattr(exc, "response", None)
        if resp and hasattr(resp, "headers"):
            ra = resp.headers.get("retry-after") or resp.headers.get("x-ratelimit-reset-requests")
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


def _backoff(attempt: int) -> float:
    base = min(2 ** attempt * 4, 45)
    return base * (0.75 + random.random() * 0.5)


# ── Gemini native HTTP ────────────────────────────────────────────────────────

def _gemini_chat(messages: list[dict], temperature: float, max_tokens: int, model: Optional[str] = None) -> dict:
    """Call Gemini via native REST — no openai package needed."""
    api_key = getattr(settings, "GEMINI_API_KEY", None) or ""
    model = model or getattr(settings, "GEMINI_MODEL", "gemini-3.5-flash-lite")

    if not api_key:
        raise ValueError("GEMINI_API_KEY not set — cannot use Gemini fallback.")

    # Convert OpenAI-style messages to Gemini contents format
    contents = []
    system_parts = []
    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        if role == "system":
            system_parts.append({"text": content})
        elif role == "assistant":
            contents.append({"role": "model", "parts": [{"text": content}]})
        else:
            contents.append({"role": "user", "parts": [{"text": content}]})

    # If only system message, combine with a placeholder user message
    if not contents:
        combined = "\n\n".join(p["text"] for p in system_parts)
        contents = [{"role": "user", "parts": [{"text": combined}]}]
        system_parts = []

    payload: dict = {"contents": contents, "generationConfig": {
        "temperature": temperature,
        "maxOutputTokens": max_tokens,
    }}
    if system_parts:
        payload["systemInstruction"] = {"parts": system_parts}

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    data = json.dumps(payload).encode("utf-8")

    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")

    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        raise ValueError(f"Gemini HTTP {exc.code}: {raw[:200]}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ConnectionError(f"Gemini connection error ({model}): {exc}") from exc

    candidate = body.get("candidates", [{}])[0]
    parts = candidate.get("content", {}).get("parts", [])
    text = "".join(p.get("text", "") for p in parts)
    usage = body.get("usageMetadata", {})
    return {
        "content": text,
        "finish_reason": candidate.get("finishReason", "STOP"),
        "tokens_in": usage.get("promptTokenCount", 0),
        "tokens_out": usage.get("candidatesTokenCount", 0),
    }


def _gemini_chat_with_retry(messages, temperature, max_tokens, retries=2, model: Optional[str] = None) -> dict:
    for attempt in range(retries + 1):
        try:
            return _gemini_chat(messages, temperature, max_tokens, model=model)
        except ValueError as exc:
            raw = str(exc)
            low = raw.lower()
            if "generaterequestsperday" in low or "perday" in low:
                model_router.mark_unhealthy("gemini", raw[:120], cooldown_secs=1800.0, model=model or settings.GEMINI_MODEL)
                raise
            # 429 from Gemini — back off and retry
            if "429" in raw and attempt < retries:
                wait = _backoff(attempt)
                logger.warning(f"Gemini rate limited — waiting {wait:.0f}s")
                time.sleep(wait)
                continue
            if "429" in raw or "resource_exhausted" in low:
                model_router.mark_unhealthy("gemini", raw[:120], cooldown_secs=60.0, model=model or settings.GEMINI_MODEL)
            elif "503" in raw or "504" in raw or "unavailable" in low or "deadline_exceeded" in low:
                model_router.mark_unhealthy("gemini", raw[:120], cooldown_secs=45.0, model=model or settings.GEMINI_MODEL)
            raise
        except ConnectionError as exc:
            if attempt < retries:
                time.sleep(_backoff(attempt))
                continue
            model_router.mark_unhealthy("gemini", str(exc)[:120], cooldown_secs=45.0, model=model or settings.GEMINI_MODEL)
            raise
    raise ValueError("Gemini: all attempts failed.")


# ── Main LLMClient ────────────────────────────────────────────────────────────

class LLMClient:
    def __init__(self):
        self._client: Optional[OpenAI] = None

    def reset(self):
        global _GROQ_QUOTA_DEAD
        with _QUOTA_LOCK:
            _GROQ_QUOTA_DEAD = False
        model_router.reset()
        self._client = None

    def _get_client(self) -> OpenAI:
        if self._client is None:
            kwargs: dict = {"api_key": settings.OPENAI_API_KEY}
            if settings.OPENAI_BASE_URL:
                kwargs["base_url"] = settings.OPENAI_BASE_URL
            self._client = OpenAI(max_retries=0, **kwargs)
            logger.info(f"P2 LLM ready: {settings.OPENAI_BASE_URL or 'openai'} model={settings.OPENAI_MODEL}")
        return self._client

    def _use_gemini(self) -> bool:
        global _GROQ_QUOTA_DEAD
        return _GROQ_QUOTA_DEAD

    def _resolve_factory_candidates(self, task_type: str) -> list[tuple[str, str]]:
        # Use shared model_router candidates, honoring Factory settings as baseline
        candidates = model_router.resolve_candidates(task_type=task_type)
        # Ensure Factory's configured OPENAI_KEY / GEMINI_KEY availability is respected
        has_groq = bool(settings.OPENAI_API_KEY)
        has_gem = bool(settings.GEMINI_API_KEY)
        filtered = []
        for prov, mdl in candidates:
            if prov == "groq" and has_groq:
                filtered.append((prov, mdl))
            elif prov == "gemini" and has_gem:
                filtered.append((prov, mdl))
        if not filtered:
            if has_gem:
                filtered.append(("gemini", TASK_MODEL_PROFILES["gemini"].get(task_type, settings.GEMINI_MODEL)))
            elif has_groq:
                filtered.append(("groq", TASK_MODEL_PROFILES["groq"].get(task_type, settings.OPENAI_MODEL)))
            else:
                filtered = candidates
        return filtered

    def chat(
        self,
        messages: list[dict],
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        retries: int = 2,
        bypass_semaphore: bool = False,
        task_type: str = "coding",
    ) -> dict:
        if not bypass_semaphore:
            acquired = _SEMAPHORE.acquire(timeout=90.0)
            if not acquired:
                raise ValueError("P2 LLM queue full — another agent is running.")
        try:
            temp = temperature if temperature is not None else settings.OPENAI_TEMPERATURE
            toks = max_tokens if max_tokens is not None else settings.OPENAI_MAX_TOKENS

            if self._use_gemini() and settings.GEMINI_API_KEY:
                logger.info("Using Gemini fallback (Groq quota exhausted)")
                gem_candidates = [
                    TASK_MODEL_PROFILES["gemini"].get(task_type, settings.GEMINI_MODEL),
                    settings.GEMINI_MODEL,
                    "gemini-3.5-flash-lite",
                ]
                seen_gm = []
                for gm in gem_candidates:
                    if gm and gm not in seen_gm:
                        seen_gm.append(gm)
                last_g_err = None
                for gm in seen_gm:
                    try:
                        return _gemini_chat_with_retry(messages, temp, toks, retries=retries, model=gm)
                    except (ValueError, ConnectionError) as gexc:
                        last_g_err = gexc
                        continue
                raise last_g_err or ValueError("Gemini fallback failed.")

            candidates = self._resolve_factory_candidates(task_type=task_type)
            per_cand_retries = 0 if len(candidates) > 1 else retries
            last_exc: Optional[Exception] = None
            for prov, mdl in candidates:
                try:
                    if prov == "gemini":
                        return _gemini_chat_with_retry(messages, temp, toks, retries=per_cand_retries, model=mdl)
                    return self._chat_retry(messages, temp, toks, per_cand_retries, model=mdl)
                except (ValueError, ConnectionError, TimeoutError, OSError) as exc:
                    last_exc = exc
                    logger.warning(f"Factory candidate ({prov}, {mdl}) failed for task_type={task_type}: {exc}")
                    continue
            if last_exc is not None:
                raise last_exc
            raise ValueError("All Factory LLM candidates failed.")
        finally:
            if not bypass_semaphore:
                _SEMAPHORE.release()

    def _chat_retry(self, messages, temperature, max_tokens, retries, model: Optional[str] = None):
        global _GROQ_QUOTA_DEAD
        client = self._get_client()
        kwargs = {
            "model": model or settings.OPENAI_MODEL,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        for attempt in range(retries + 1):
            try:
                response = client.chat.completions.create(**kwargs)
                choice = response.choices[0]
                return {
                    "content": choice.message.content,
                    "finish_reason": choice.finish_reason,
                    "tokens_in": getattr(response.usage, "prompt_tokens", 0) or 0,
                    "tokens_out": getattr(response.usage, "completion_tokens", 0) or 0,
                }
            except AuthenticationError as exc:
                model_router.mark_unhealthy("groq", "authentication failed", permanent=True)
                raise ValueError(f"Auth failed — check OPENAI_API_KEY: {exc}") from exc
            except RateLimitError as exc:
                raw = str(exc)
                chosen_model = model or settings.OPENAI_MODEL
                if _is_daily_quota(raw):
                    model_router.mark_unhealthy("groq", "daily quota exhausted", cooldown_secs=1800.0, model=chosen_model)
                    raise ValueError(f"Groq daily quota exhausted ({chosen_model}): {raw[:120]}") from exc
                if attempt >= retries:
                    model_router.mark_unhealthy("groq", "rate limited", cooldown_secs=60.0, model=chosen_model)
                    raise ValueError(f"Rate limited after {retries+1} attempts. {raw[:120]}") from exc
                wait = _retry_after_secs(exc) or _backoff(attempt)
                logger.warning(f"Rate limited — waiting {wait:.0f}s (attempt {attempt+1}/{retries+1})")
                time.sleep(wait)
                continue
            except APIConnectionError as exc:
                if attempt < retries:
                    time.sleep(_backoff(attempt))
                    continue
                model_router.mark_unhealthy("groq", "connection error", cooldown_secs=60.0)
                raise ConnectionError(f"Cannot connect: {exc}") from exc
            except APIStatusError as exc:
                if exc.status_code >= 500 and attempt < retries:
                    time.sleep(_backoff(attempt))
                    continue
                if exc.status_code >= 500:
                    model_router.mark_unhealthy("groq", f"HTTP {exc.status_code}", cooldown_secs=60.0)
                raise ValueError(f"API {exc.status_code}: {exc.message}") from exc
            except Exception as exc:
                raise ValueError(f"Unexpected LLM error: {exc}") from exc
        raise ValueError("All attempts failed.")

    def chat_json(
        self,
        messages: list[dict],
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        task_type: str = "coding",
    ) -> tuple[dict, int, int]:
        result = self.chat(messages, temperature=temperature, max_tokens=max_tokens, task_type=task_type)
        content = result.get("content") or ""
        tin, tout = result["tokens_in"], result["tokens_out"]
        parsed = self._parse_json(content)
        if parsed is not None:
            return parsed, tin, tout
        if not content.strip():
            # Empty response from first candidate -> try alternate provider/model via fallback
            candidates = self._resolve_factory_candidates(task_type=task_type)
            temp = temperature if temperature is not None else settings.OPENAI_TEMPERATURE
            toks = max_tokens if max_tokens is not None else settings.OPENAI_MAX_TOKENS
            for prov, mdl in candidates[1:]:
                try:
                    alt = (
                        _gemini_chat_with_retry(messages, temp, toks, model=mdl)
                        if prov == "gemini"
                        else self._chat_retry(messages, temp, toks, 1, model=mdl)
                    )
                    alt_content = alt.get("content") or ""
                    tin += alt.get("tokens_in", 0)
                    tout += alt.get("tokens_out", 0)
                    parsed = self._parse_json(alt_content)
                    if parsed is not None:
                        return parsed, tin, tout
                    if alt_content.strip():
                        content = alt_content
                        break
                except Exception:
                    continue
        if not content.strip():
            raise ValueError("Agent returned empty response")
        # One repair attempt
        repair = messages + [
            {"role": "assistant", "content": content[:3000]},
            {"role": "user", "content": "Return ONLY a valid JSON object. No markdown, no explanation."},
        ]
        result2 = self.chat(repair, temperature=0.0, max_tokens=max_tokens, task_type=task_type)
        parsed = self._parse_json(result2.get("content") or "")
        if parsed is not None:
            return parsed, tin + result2["tokens_in"], tout + result2["tokens_out"]
        raise ValueError("Agent returned invalid JSON after repair attempt")

    @staticmethod
    def _parse_json(text: str) -> Optional[dict]:
        text = text.strip()
        if not text:
            return None
        if text.startswith("```"):
            parts = text.split("```")
            if len(parts) >= 2:
                text = parts[1]
                if text.startswith("json"):
                    text = text[4:]
                text = text.strip()
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end <= start:
            return None
        try:
            return json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            return None

    async def test_connection(self) -> bool:
        import asyncio
        return await asyncio.get_event_loop().run_in_executor(None, self._test_sync)

    def _test_sync(self) -> bool:
        # Try primary first (with fast chat profile), then Gemini directly
        try:
            result = self.chat(
                [{"role": "user", "content": "Reply: OK"}],
                max_tokens=64, retries=0, bypass_semaphore=True, task_type="chat",
            )
            return bool(result.get("content")) or result.get("finish_reason") in (
                "stop", "end_turn", "length", "STOP", "MAX_TOKENS"
            )
        except Exception:
            # Try Gemini directly
            try:
                result = _gemini_chat(
                    [{"role": "user", "content": "Reply: OK"}],
                    temperature=0.0, max_tokens=64,
                )
                return bool(result.get("content")) or result.get("finish_reason") in (
                    "stop", "end_turn", "length", "STOP", "MAX_TOKENS"
                )
            except Exception:
                return False


llm_client = LLMClient()
