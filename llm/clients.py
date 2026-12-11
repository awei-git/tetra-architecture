"""Unified LLM clients for analysis and report generation.

One async ``generate(prompt, system, temperature)`` interface over several providers, a CLI
bridge client (Claude Code) that uses a subscription quota instead of API billing, and a
tier router that picks a cheap model by default and a stronger one for critical steps.

Keys come from the environment only (``create_clients``); nothing here reads a config file.
Provider SDKs are imported when a client is constructed, so the router and the debate can be
imported and tested without any SDK installed.
"""

import asyncio
import logging
import os
import shutil
import subprocess
from abc import ABC, abstractmethod
from typing import Mapping, Optional

import httpx
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type

logger = logging.getLogger(__name__)

_QUOTA_MARKERS = ("usage limit", "rate limit", "quota", "too many requests", "429")


def is_claude_cli_quota_error(stderr: str) -> bool:
    """True when the CLI's error text says the subscription quota is used up (retry later, or
    fall through to the next provider) rather than that the call itself was wrong."""
    text = (stderr or "").lower()
    return any(marker in text for marker in _QUOTA_MARKERS)


class LLMClientError(Exception):
    pass


class RateLimitError(LLMClientError):
    pass


class LLMTimeoutError(LLMClientError):
    """The request ran into its per-request timeout."""


# Per-request timeout. Every client passes one on every call: the constructor argument wins,
# then TETRA_LLM_TIMEOUT_SECONDS, then the client's own default (600 s; Gemini 120 s). For the
# SDK clients it bounds each read; connecting keeps the SDKs' 5 s.
#
# Retries. The OpenAI and Anthropic SDKs (DeepSeek goes through the OpenAI one) retry
# connection errors, timeouts and 408/409/429/5xx themselves (default max_retries = 2), so
# one generate() can spend up to three timeouts before it raises LLMTimeoutError. The
# tenacity decorator on those three clients retries RateLimitError only: generate() rewraps
# every other exception as LLMClientError, and a second retry layer over the SDK's would
# allow nine timeouts per call. The Gemini decorator has no filter and retries any failure,
# timeouts included, three times.
DEFAULT_TIMEOUT_SECONDS = 600.0
TIMEOUT_ENV = "TETRA_LLM_TIMEOUT_SECONDS"
_TIMEOUT_CLASS_NAMES = ("APITimeoutError", "DeadlineExceeded", "TimeoutExpired")


def resolve_timeout(explicit: Optional[float], default: float) -> float:
    """Seconds: ``explicit`` if given, else TETRA_LLM_TIMEOUT_SECONDS, else ``default``."""
    if explicit is not None:
        value = float(explicit)
        if value <= 0:
            raise ValueError(f"timeout must be positive, got {explicit!r}")
        return value
    raw = os.environ.get(TIMEOUT_ENV, "").strip()
    if raw:
        try:
            value = float(raw)
            if value > 0:
                return value
        except ValueError:
            pass
        logger.warning(f"{TIMEOUT_ENV}={raw!r} is not a positive number; using {default:g}s")
    return float(default)


def is_timeout_error(exc: BaseException) -> bool:
    """True for a timeout raised by httpx, a provider SDK, asyncio or subprocess."""
    seen = exc
    while seen is not None:
        if isinstance(seen, (TimeoutError, asyncio.TimeoutError, httpx.TimeoutException)):
            return True
        if type(seen).__name__ in _TIMEOUT_CLASS_NAMES:
            return True
        seen = seen.__cause__
    return False


class BaseLLMClient(ABC):
    DEFAULT_TIMEOUT_SECONDS = DEFAULT_TIMEOUT_SECONDS

    def __init__(self, name: str, model: str, api_key: str, max_tokens: int = 8000, temperature: float = 0.1,
                 timeout: Optional[float] = None):
        self.name = name
        self.model = model
        self.api_key = api_key
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.timeout_seconds = resolve_timeout(timeout, self.DEFAULT_TIMEOUT_SECONDS)
        self.total_tokens_used = 0
        self.total_requests = 0

    def _request_timeout(self) -> httpx.Timeout:
        """The per-request timeout for an httpx-based SDK; connecting keeps the SDKs' 5 s."""
        return httpx.Timeout(self.timeout_seconds, connect=min(5.0, self.timeout_seconds))

    @abstractmethod
    async def generate(self, prompt: str, system: Optional[str] = None, temperature: Optional[float] = None) -> str:
        pass

    def get_stats(self) -> dict:
        return {"provider": self.name, "model": self.model, "requests": self.total_requests,
                "tokens": self.total_tokens_used, "timeout_seconds": self.timeout_seconds}


class OpenAIClient(BaseLLMClient):
    def __init__(self, api_key: str, model: str = "gpt-5.2", max_tokens: int = 8000, temperature: float = 0.1,
                 timeout: Optional[float] = None):
        super().__init__("openai", model, api_key, max_tokens, temperature, timeout)
        from openai import AsyncOpenAI

        self.client = AsyncOpenAI(api_key=api_key)

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=4, max=60),
           retry=retry_if_exception_type(RateLimitError), reraise=True)
    async def generate(self, prompt: str, system: Optional[str] = None, temperature: Optional[float] = None) -> str:
        try:
            messages = []
            if system:
                messages.append({"role": "system", "content": system})
            messages.append({"role": "user", "content": prompt})
            response = await self.client.chat.completions.create(
                model=self.model, messages=messages,
                max_completion_tokens=self.max_tokens,
                temperature=temperature or self.temperature,
                timeout=self._request_timeout(),
            )
            self.total_requests += 1
            if response.usage:
                self.total_tokens_used += response.usage.total_tokens
            content = response.choices[0].message.content
            if not content:
                raise LLMClientError("OpenAI returned empty response")
            return content
        except Exception as e:
            if is_timeout_error(e):
                raise LLMTimeoutError(f"OpenAI: timed out ({self.timeout_seconds:g}s per request): {e}")
            if "rate_limit" in str(e).lower():
                raise RateLimitError(str(e))
            raise LLMClientError(f"OpenAI: {e}")


class ClaudeClient(BaseLLMClient):
    def __init__(self, api_key: str, model: str = "claude-opus-4-6", max_tokens: int = 8000, temperature: float = 0.1,
                 timeout: Optional[float] = None):
        super().__init__("claude", model, api_key, max_tokens, temperature, timeout)
        from anthropic import AsyncAnthropic

        self.client = AsyncAnthropic(api_key=api_key)

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=4, max=60),
           retry=retry_if_exception_type(RateLimitError), reraise=True)
    async def generate(self, prompt: str, system: Optional[str] = None, temperature: Optional[float] = None) -> str:
        try:
            response = await self.client.messages.create(
                model=self.model, max_tokens=self.max_tokens,
                temperature=temperature or self.temperature,
                system=system or "",
                messages=[{"role": "user", "content": prompt}],
                timeout=self._request_timeout(),
            )
            self.total_requests += 1
            if response.usage:
                self.total_tokens_used += response.usage.input_tokens + response.usage.output_tokens
            content = response.content[0].text if response.content else None
            if not content:
                raise LLMClientError("Claude returned empty response")
            return content
        except Exception as e:
            if is_timeout_error(e):
                raise LLMTimeoutError(f"Claude: timed out ({self.timeout_seconds:g}s per request): {e}")
            if "rate_limit" in str(e).lower():
                raise RateLimitError(str(e))
            raise LLMClientError(f"Claude: {e}")


class DeepSeekClient(BaseLLMClient):
    def __init__(self, api_key: str, model: str = "deepseek-v4-pro", max_tokens: int = 8000, temperature: float = 0.1,
                 timeout: Optional[float] = None):
        super().__init__("deepseek", model, api_key, max_tokens, temperature, timeout)
        from openai import AsyncOpenAI

        self.client = AsyncOpenAI(api_key=api_key, base_url="https://api.deepseek.com/v1")

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=4, max=60),
           retry=retry_if_exception_type(RateLimitError), reraise=True)
    async def generate(self, prompt: str, system: Optional[str] = None, temperature: Optional[float] = None) -> str:
        try:
            messages = []
            if system:
                messages.append({"role": "system", "content": system})
            messages.append({"role": "user", "content": prompt})
            response = await self.client.chat.completions.create(
                model=self.model, messages=messages,
                max_tokens=self.max_tokens,
                temperature=temperature or self.temperature,
                timeout=self._request_timeout(),
            )
            self.total_requests += 1
            if response.usage:
                self.total_tokens_used += response.usage.total_tokens
            content = response.choices[0].message.content
            if not content:
                raise LLMClientError("DeepSeek returned empty response")
            return content
        except Exception as e:
            if is_timeout_error(e):
                raise LLMTimeoutError(f"DeepSeek: timed out ({self.timeout_seconds:g}s per request): {e}")
            if "rate_limit" in str(e).lower():
                raise RateLimitError(str(e))
            raise LLMClientError(f"DeepSeek: {e}")


class GeminiClient(BaseLLMClient):
    DEFAULT_TIMEOUT_SECONDS = 120.0

    def __init__(self, api_key: str, model: str = "gemini-3-flash-preview", max_tokens: int = 8000, temperature: float = 0.1,
                 timeout: Optional[float] = None):
        super().__init__("gemini", model, api_key, max_tokens, temperature, timeout)
        import google.generativeai as genai
        genai.configure(api_key=api_key)
        safety = [
            {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"},
            {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"},
            {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE"},
            {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE"},
        ]
        self._model = genai.GenerativeModel(model, safety_settings=safety)

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=4, max=60), reraise=True)
    async def generate(self, prompt: str, system: Optional[str] = None, temperature: Optional[float] = None) -> str:
        try:
            full_prompt = f"{system}\n\n{prompt}" if system else prompt
            gen_config = {"temperature": temperature or self.temperature, "max_output_tokens": self.max_tokens}
            tool_config = {"function_calling_config": {"mode": "NONE"}}
            loop = asyncio.get_event_loop()
            response = await loop.run_in_executor(
                None,
                lambda: self._model.generate_content(
                    full_prompt, generation_config=gen_config,
                    tools=None, tool_config=tool_config,
                    request_options={"timeout": self.timeout_seconds},
                ),
            )
            self.total_requests += 1
            if hasattr(response, "usage_metadata") and response.usage_metadata:
                self.total_tokens_used += response.usage_metadata.total_token_count
            content = response.text
            if not content:
                raise LLMClientError("Gemini returned empty response")
            return content
        except Exception as e:
            if is_timeout_error(e):
                raise LLMTimeoutError(f"Gemini: timed out ({self.timeout_seconds:g}s per request): {e}")
            if "quota" in str(e).lower() or "rate" in str(e).lower():
                raise RateLimitError(str(e))
            raise LLMClientError(f"Gemini: {e}")


class ClaudeCLIClient(BaseLLMClient):
    """Bridge to the Claude Code CLI: uses a subscription quota, not API billing."""

    DEFAULT_TIMEOUT_SECONDS = 600.0

    def __init__(self, model: str = "sonnet", max_tokens: int = 8000, temperature: float = 0.1,
                 timeout: Optional[float] = None):
        super().__init__("claude-cli", model, api_key="subscription", max_tokens=max_tokens, temperature=temperature,
                         timeout=timeout)
        self._cli_path = shutil.which("claude")
        if not self._cli_path:
            raise LLMClientError("claude CLI not found in PATH")

    async def generate(self, prompt: str, system: Optional[str] = None, temperature: Optional[float] = None) -> str:
        full_prompt = f"{system}\n\n{prompt}" if system else prompt
        cmd = [
            self._cli_path, "-p", full_prompt,
            "--model", self.model,
            "--max-turns", "1",
            "--output-format", "text",
        ]
        try:
            loop = asyncio.get_event_loop()
            proc = await loop.run_in_executor(
                None,
                lambda: subprocess.run(cmd, capture_output=True, text=True, timeout=self.timeout_seconds),
            )
            self.total_requests += 1
            if proc.returncode != 0:
                err = proc.stderr.strip()[:200]
                if is_claude_cli_quota_error(err):
                    raise RateLimitError(f"claude CLI quota exhausted: {err}")
                raise LLMClientError(f"claude CLI exited {proc.returncode}: {err}")
            content = proc.stdout.strip()
            if not content:
                raise LLMClientError("claude CLI returned empty response")
            return content
        except subprocess.TimeoutExpired:
            raise LLMTimeoutError(f"claude CLI timed out ({self.timeout_seconds:g}s)")
        except LLMClientError:
            raise
        except Exception as e:
            raise LLMClientError(f"claude CLI: {e}")


# ---------------------------------------------------------------------------
# Tier-based routing
# ---------------------------------------------------------------------------

# Task tiers determine which provider to use:
#   "critical"  — debate synthesis, final report, scenario analysis
#   "macro"     — long-context macro reasoning and debate macro leg
#   "standard"  — narrative analysis, recommendations, summaries
#   "routine"   — factor reviews, challenges, simple classification

TIER_PREFERENCE = {
    "critical": ["gemini", "claude", "openai", "deepseek", "claude-cli"],
    "macro":    ["claude", "openai", "gemini", "deepseek", "claude-cli"],
    "standard": ["deepseek", "gemini", "claude", "openai"],
    "routine":  ["deepseek", "gemini"],
}


def get_routed_client(clients: dict[str, "BaseLLMClient"], tier: str = "standard") -> Optional["BaseLLMClient"]:
    """Pick the best available client for a given task tier."""
    preference = TIER_PREFERENCE.get(tier, TIER_PREFERENCE["standard"])
    for name in preference:
        if name in clients:
            logger.debug(f"Routing tier={tier} -> {name}")
            return clients[name]
    # Fallback: return any available client
    return next(iter(clients.values()), None)


def create_clients(env: Optional[Mapping[str, str]] = None) -> dict[str, BaseLLMClient]:
    """Create every client whose key is present in the environment (or in ``env``).

    Variables: OPENAI_API_KEY, DEEPSEEK_API_KEY, ANTHROPIC_API_KEY, GEMINI_API_KEY, and optional
    OPENAI_MODEL, DEEPSEEK_MODEL, GEMINI_MODEL. A ``claude`` binary on PATH adds the CLI bridge.
    """
    env = os.environ if env is None else env
    clients = {}

    # CLI bridge client (subscription-based, no API cost)
    if shutil.which("claude"):
        try:
            clients["claude-cli"] = ClaudeCLIClient(model="sonnet")
            logger.info("Claude CLI bridge enabled (subscription)")
        except LLMClientError as e:
            logger.warning(f"Claude CLI bridge unavailable: {e}")

    # API-based clients
    if env.get("OPENAI_API_KEY"):
        clients["openai"] = OpenAIClient(env["OPENAI_API_KEY"], model=env.get("OPENAI_MODEL") or "gpt-5.2")
    if env.get("DEEPSEEK_API_KEY"):
        clients["deepseek"] = DeepSeekClient(env["DEEPSEEK_API_KEY"],
                                             model=env.get("DEEPSEEK_MODEL") or "deepseek-v4-pro")
    if env.get("ANTHROPIC_API_KEY"):
        clients["claude"] = ClaudeClient(env["ANTHROPIC_API_KEY"])
    if env.get("GEMINI_API_KEY"):
        clients["gemini"] = GeminiClient(env["GEMINI_API_KEY"],
                                         model=env.get("GEMINI_MODEL") or "gemini-3-flash-preview")

    logger.info(f"Initialized LLM clients: {', '.join(clients.keys())}")
    return clients
