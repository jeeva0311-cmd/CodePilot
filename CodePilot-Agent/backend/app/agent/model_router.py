"""
Task-specific model routing & intelligent bidirectional provider fallback.

Routes each LLM request (`task_type`) to an appropriate model for the active
provider (Groq or Google Gemini), and automatically falls back across models
and providers on quota exhaustion, rate limits, auth failures, or outages
using short-lived cooldowns instead of permanent session lockouts.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Optional

from app.config import settings

logger = logging.getLogger("codepilot.router")

# Canonical task types used across CodePilot and Factory
TASK_MODEL_PROFILES: dict[str, dict[str, str]] = {
    "groq": {
        "intent":       "openai/gpt-oss-20b",
        "compaction":   "openai/gpt-oss-20b",
        "chat":         "openai/gpt-oss-20b",
        "docs":         "openai/gpt-oss-20b",
        "coding":       "openai/gpt-oss-120b",
        "verification": "qwen/qwen3.8-27b",
        "planning":     "openai/gpt-oss-120b",
        "debugging":    "openai/gpt-oss-120b",
    },
    "gemini": {
        "intent":       "gemini-3.5-flash-lite",
        "compaction":   "gemini-3.5-flash-lite",
        "chat":         "gemini-3.5-flash-lite",
        "docs":         "gemini-3.5-flash",
        "coding":       "gemini-3.5-flash",
        "verification": "gemini-3.5-flash",
        "planning":     "gemini-3.8-flash",
        "debugging":    "gemini-3.8-flash",
    },
}

# Mapping from Factory agent names to task types
AGENT_TASK_TYPE_MAP: dict[str, str] = {
    "product_analyst": "planning",
    "architect":       "planning",
    "planner":         "planning",
    "coder":           "coding",
    "qa":              "verification",
    "debugger":        "debugging",
    "security":        "verification",
    "docs":            "docs",
}


@dataclass
class ProviderHealth:
    unhealthy_until: float = 0.0
    reason: str = ""
    permanent: bool = False


class ModelRouter:
    """Thread-safe task router and provider health tracker."""

    def __init__(self):
        self._lock = threading.Lock()
        self._health: dict[str, ProviderHealth] = {
            "groq": ProviderHealth(),
            "gemini": ProviderHealth(),
        }
        self._model_health: dict[tuple[str, str], ProviderHealth] = {}

    def reset(self):
        with self._lock:
            self._health = {
                "groq": ProviderHealth(),
                "gemini": ProviderHealth(),
            }
            self._model_health = {}

    @staticmethod
    def is_provider_configured(provider: str) -> bool:
        if provider == "groq":
            k = settings.GROQ_API_KEY
            return bool(k and k not in ("", "your-groq-key-here"))
        if provider == "gemini":
            k = settings.GEMINI_API_KEY
            return bool(k and k not in ("", "your-gemini-key-here"))
        return False

    def mark_unhealthy(
        self,
        provider: str,
        reason: str,
        cooldown_secs: float = 60.0,
        permanent: bool = False,
        model: Optional[str] = None,
    ):
        with self._lock:
            until = float("inf") if permanent else (time.time() + cooldown_secs)
            entry = ProviderHealth(unhealthy_until=until, reason=reason, permanent=permanent)
            if model:
                self._model_health[(provider, model)] = entry
                logger.warning(
                    f"Model '{provider}/{model}' marked unhealthy ({'permanent' if permanent else f'{cooldown_secs:.0f}s'}): {reason}"
                )
            else:
                self._health[provider] = entry
                logger.warning(
                    f"Provider '{provider}' marked unhealthy ({'permanent' if permanent else f'{cooldown_secs:.0f}s'}): {reason}"
                )

    def is_model_healthy(self, provider: str, model: str) -> bool:
        if not self.is_healthy(provider):
            return False
        with self._lock:
            st = self._model_health.get((provider, model))
            if st is None:
                return True
            if st.permanent:
                return False
            if st.unhealthy_until > time.time():
                return False
            if st.unhealthy_until > 0:
                del self._model_health[(provider, model)]
            return True

    def is_healthy(self, provider: str) -> bool:
        with self._lock:
            st = self._health.get(provider)
            if st is None:
                return True
            if st.permanent:
                return False
            if st.unhealthy_until > time.time():
                return False
            # Cooldown expired -> recover automatically
            if st.unhealthy_until > 0:
                self._health[provider] = ProviderHealth()
            return True

    def status_snapshot(self) -> dict:
        with self._lock:
            now = time.time()
            out = {}
            for p, st in self._health.items():
                healthy = (not st.permanent) and (st.unhealthy_until <= now)
                out[p] = {
                    "configured": self.is_provider_configured(p),
                    "healthy": healthy,
                    "reason": "" if healthy else st.reason,
                    "cooldown_remaining_s": 0 if healthy or st.permanent else round(max(0.0, st.unhealthy_until - now), 1),
                }
            return out

    @staticmethod
    def _model_matches_provider(provider: str, model: str) -> bool:
        m = (model or "").strip().lower()
        if not m:
            return False
        if provider == "gemini":
            return m.startswith("gemini")
        return not m.startswith("gemini")

    @staticmethod
    def default_model_for(provider: str) -> str:
        if provider == "groq":
            m = settings.GROQ_MODEL
            return m if ModelRouter._model_matches_provider("groq", m) else "openai/gpt-oss-20b"
        m = settings.GEMINI_MODEL
        return m if ModelRouter._model_matches_provider("gemini", m) else "gemini-3.5-flash"

    @staticmethod
    def task_model_for(provider: str, task_type: str = "chat") -> str:
        profile = TASK_MODEL_PROFILES.get(provider, {})
        base = ModelRouter.default_model_for(provider)
        if task_type in ("intent", "compaction", "chat"):
            return base
        return profile.get(task_type, base)

    def resolve_candidates(
        self,
        task_type: str = "chat",
        preferred_provider: Optional[str] = None,
        explicit_model: Optional[str] = None,
    ) -> list[tuple[str, str]]:
        """
        Return ordered list of `(provider, model)` candidates to try.
        - Respects active/preferred provider first when configured & healthy.
        - Includes same-provider baseline model fallback when a specialized model
          differs from the user's configured baseline model.
        - Includes cross-provider fallback (Groq <-> Gemini) whenever the other
          provider is configured.
        """
        primary = (preferred_provider or settings.ACTIVE_PROVIDER or "groq").lower()
        if primary not in ("groq", "gemini"):
            primary = "groq"
        secondary = "gemini" if primary == "groq" else "groq"

        ordered_providers: list[str] = []
        # Healthy & configured providers come first; unhealthy-but-configured kept as last-ditch
        for p in (primary, secondary):
            if self.is_provider_configured(p) and self.is_healthy(p):
                ordered_providers.append(p)
        for p in (primary, secondary):
            if self.is_provider_configured(p) and p not in ordered_providers:
                ordered_providers.append(p)

        # If neither key looks configured (e.g., mocked tests), still include primary so client raises/runs as expected
        if not ordered_providers:
            ordered_providers = [primary]

        candidates: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()

        def _add(prov: str, mdl: str):
            pair = (prov, mdl)
            if mdl and pair not in seen:
                seen.add(pair)
                candidates.append(pair)

        for idx, prov in enumerate(ordered_providers):
            if idx == 0 and explicit_model and self._model_matches_provider(prov, explicit_model):
                _add(prov, explicit_model)
            task_mdl = self.task_model_for(prov, task_type)
            default_mdl = self.default_model_for(prov)
            _add(prov, task_mdl)
            if default_mdl != task_mdl:
                _add(prov, default_mdl)
            # Verified reserve models for the same provider so quotas on one model
            # don't block another healthy model before falling back cleanly
            reserves = (
                ("openai/gpt-oss-20b", "qwen/qwen3.8-27b")
                if prov == "groq"
                else ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.5-flash")
            )
            for rm in reserves:
                _add(prov, rm)

        # Deprioritize individually unhealthy models behind healthy models
        healthy_cands = [c for c in candidates if self.is_model_healthy(c[0], c[1])]
        unhealthy_cands = [c for c in candidates if c not in healthy_cands]
        return healthy_cands + unhealthy_cands

    def get_langchain_chat_model(
        self,
        task_type: str = "chat",
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ):
        """Return a LangChain BaseChatModel (`ChatGroq` or `ChatGoogleGenerativeAI`) for the routed candidate."""
        candidates = self.resolve_candidates(task_type=task_type)
        prov, model = candidates[0]
        temp = temperature if temperature is not None else settings.OPENAI_TEMPERATURE
        toks = max_tokens if max_tokens is not None else settings.OPENAI_MAX_TOKENS
        if prov == "gemini":
            from langchain_google_genai import ChatGoogleGenerativeAI
            return ChatGoogleGenerativeAI(
                model=model,
                google_api_key=settings.GEMINI_API_KEY,
                temperature=temp,
                max_output_tokens=toks,
            )
        from langchain_groq import ChatGroq
        return ChatGroq(
            model=model,
            groq_api_key=settings.GROQ_API_KEY,
            temperature=temp,
            max_tokens=toks,
        )


model_router = ModelRouter()
