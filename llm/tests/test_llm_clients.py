"""Per-request timeouts and the retry policy of the LLM clients. No provider SDK, no network, no keys."""
from __future__ import annotations

import asyncio
import subprocess
import sys
from types import ModuleType, SimpleNamespace

import httpx
import pytest
from tenacity import wait_none

from llm import clients as lc
from llm.clients import (
    ClaudeCLIClient,
    ClaudeClient,
    DeepSeekClient,
    GeminiClient,
    LLMClientError,
    LLMTimeoutError,
    OpenAIClient,
    resolve_timeout,
)


class Scripted:
    """Stands in for ``chat.completions`` / ``messages``: replays outcomes, records kwargs."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


CHAT_OK = SimpleNamespace(usage=None, choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))])
MESSAGE_OK = SimpleNamespace(usage=None, content=[SimpleNamespace(text="ok")])


def _openai(*outcomes, cls=OpenAIClient, **kwargs):
    client = cls("test-key", **kwargs)
    scripted = Scripted(*outcomes)
    client.client = SimpleNamespace(chat=SimpleNamespace(completions=scripted))
    return client, scripted


def _claude(*outcomes, **kwargs):
    client = ClaudeClient("test-key", **kwargs)
    scripted = Scripted(*outcomes)
    client.client = SimpleNamespace(messages=scripted)
    return client, scripted


@pytest.fixture(autouse=True)
def _no_env_timeout_and_stub_sdks(monkeypatch):
    """The clients import their SDK when constructed; the tests replace the SDK's client object
    anyway, so an empty stand-in module is enough and no SDK has to be installed."""
    monkeypatch.delenv(lc.TIMEOUT_ENV, raising=False)

    class SdkClient:
        def __init__(self, **_kwargs):
            pass

    for module, attr in (("openai", "AsyncOpenAI"), ("anthropic", "AsyncAnthropic")):
        stub = ModuleType(module)
        setattr(stub, attr, SdkClient)
        monkeypatch.setitem(sys.modules, module, stub)


def test_timeout_resolution_order(monkeypatch):
    assert resolve_timeout(None, 600.0) == 600.0
    monkeypatch.setenv(lc.TIMEOUT_ENV, "45")
    assert resolve_timeout(None, 600.0) == 45.0          # environment beats the client default
    assert resolve_timeout(10, 600.0) == 10.0            # constructor argument beats both
    monkeypatch.setenv(lc.TIMEOUT_ENV, "soon")
    assert resolve_timeout(None, 120.0) == 120.0         # unusable value: the default, with a warning
    monkeypatch.setenv(lc.TIMEOUT_ENV, "0")
    assert resolve_timeout(None, 120.0) == 120.0
    with pytest.raises(ValueError):
        resolve_timeout(0, 600.0)


def test_class_defaults():
    assert OpenAIClient.DEFAULT_TIMEOUT_SECONDS == 600.0     # the SDKs' own read timeout, stated
    assert ClaudeClient.DEFAULT_TIMEOUT_SECONDS == 600.0
    assert DeepSeekClient.DEFAULT_TIMEOUT_SECONDS == 600.0
    assert GeminiClient.DEFAULT_TIMEOUT_SECONDS == 120.0
    assert ClaudeCLIClient.DEFAULT_TIMEOUT_SECONDS == 600.0


@pytest.mark.parametrize("build, ok", [
    (lambda **kw: _openai(CHAT_OK, **kw), CHAT_OK),
    (lambda **kw: _openai(CHAT_OK, cls=DeepSeekClient, **kw), CHAT_OK),
    (lambda **kw: _claude(MESSAGE_OK, **kw), MESSAGE_OK),
])
def test_sdk_clients_pass_a_timeout_on_every_request(build, ok, monkeypatch):
    client, scripted = build()
    assert asyncio.run(client.generate("p", system="s")) == "ok"
    sent = scripted.calls[0]["timeout"]
    assert isinstance(sent, httpx.Timeout) and sent.read == 600.0 and sent.connect == 5.0
    assert client.get_stats()["timeout_seconds"] == 600.0

    client, scripted = build(timeout=30)
    asyncio.run(client.generate("p"))
    assert scripted.calls[0]["timeout"].read == 30.0

    monkeypatch.setenv(lc.TIMEOUT_ENV, "90")
    client, scripted = build()
    asyncio.run(client.generate("p"))
    assert scripted.calls[0]["timeout"].read == 90.0 and client.timeout_seconds == 90.0


@pytest.mark.parametrize("build", [
    lambda *o: _openai(*o), lambda *o: _openai(*o, cls=DeepSeekClient), lambda *o: _claude(*o),
])
def test_a_timeout_is_classified_and_not_retried_by_the_decorator(build):
    # Transport retries belong to the SDK (stubbed out here); tenacity must not add its own.
    client, scripted = build(httpx.ReadTimeout("no bytes for 600s"), CHAT_OK)
    with pytest.raises(LLMTimeoutError) as err:
        asyncio.run(client.generate("p"))
    assert "600s per request" in str(err.value)
    assert len(scripted.calls) == 1

    client, scripted = build(httpx.ConnectError("refused"), CHAT_OK)
    with pytest.raises(LLMClientError) as err:
        asyncio.run(client.generate("p"))
    assert not isinstance(err.value, LLMTimeoutError)
    assert len(scripted.calls) == 1


def test_sdk_timeout_exceptions_are_recognised_by_name_and_cause():
    class APITimeoutError(Exception):
        pass

    wrapped = RuntimeError("request failed")
    wrapped.__cause__ = httpx.ConnectTimeout("connect")
    assert lc.is_timeout_error(APITimeoutError("Request timed out."))
    assert lc.is_timeout_error(wrapped)
    assert lc.is_timeout_error(subprocess.TimeoutExpired("claude", 600))
    assert not lc.is_timeout_error(RuntimeError("429 rate_limit"))


def test_rate_limit_is_still_retried_three_times(monkeypatch):
    monkeypatch.setattr(OpenAIClient.generate.retry, "wait", wait_none())
    client, scripted = _openai(RuntimeError("429 rate_limit_exceeded"), RuntimeError("rate_limit"), CHAT_OK)
    assert asyncio.run(client.generate("p")) == "ok"
    assert len(scripted.calls) == 3

    client, scripted = _openai(*[RuntimeError("rate_limit")] * 3)
    with pytest.raises(lc.RateLimitError):
        asyncio.run(client.generate("p"))
    assert len(scripted.calls) == 3


def test_gemini_passes_its_timeout_as_a_request_option(monkeypatch):
    seen: list[dict] = []

    class Model:
        def __init__(self, *_a, **_kw):
            pass

        def generate_content(self, _prompt, **kwargs):
            seen.append(kwargs)
            return SimpleNamespace(text="ok", usage_metadata=None)

    genai = ModuleType("google.generativeai")
    genai.configure = lambda **_kw: None
    genai.GenerativeModel = Model
    google = ModuleType("google")
    google.generativeai = genai
    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setitem(sys.modules, "google.generativeai", genai)

    client = GeminiClient("test-key")
    assert asyncio.run(client.generate("p")) == "ok"
    assert seen[0]["request_options"] == {"timeout": 120.0}
    assert GeminiClient("test-key", timeout=20).timeout_seconds == 20.0


def test_cli_client_bounds_the_subprocess_and_reports_a_timeout(monkeypatch):
    monkeypatch.setattr(lc.shutil, "which", lambda _name: "/usr/local/bin/claude")
    seen: list[dict] = []

    def fake_run(cmd, **kwargs):
        seen.append(kwargs)
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(lc.subprocess, "run", fake_run)
    client = ClaudeCLIClient(timeout=7)
    with pytest.raises(LLMTimeoutError) as err:
        asyncio.run(client.generate("p"))
    assert seen[0]["timeout"] == 7.0 and "7s" in str(err.value)
    assert ClaudeCLIClient().get_stats()["timeout_seconds"] == 600.0
