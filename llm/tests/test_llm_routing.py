"""Tier routing and debate role assignment, with stand-in clients (no provider SDK, no network)."""
from dataclasses import dataclass

from llm.clients import TIER_PREFERENCE, create_clients, get_routed_client, is_claude_cli_quota_error
from llm.debate import _assign_debate_roles, _synthesis_chain


@dataclass
class DummyClient:
    name: str


def test_macro_tier_routes_to_claude_when_available() -> None:
    clients = {
        "openai": DummyClient("openai"),
        "claude": DummyClient("claude"),
        "deepseek": DummyClient("deepseek"),
    }

    routed = get_routed_client(clients, tier="macro")

    assert routed is clients["claude"]


def test_routing_walks_the_tier_preference_and_falls_back_to_any_client() -> None:
    clients = {"openai": DummyClient("openai"), "gemini": DummyClient("gemini")}

    assert get_routed_client(clients, tier="routine") is clients["gemini"]   # deepseek absent: next one
    assert get_routed_client(clients, tier="no-such-tier") is clients["gemini"]   # unknown tier = standard
    assert get_routed_client({"openai": clients["openai"]}, tier="routine") is clients["openai"]   # any client
    assert get_routed_client({}, tier="critical") is None
    assert TIER_PREFERENCE["routine"] == ["deepseek", "gemini"]


def test_debate_role_assignment_prefers_claude_for_macro_leg() -> None:
    clients = {
        "openai": DummyClient("openai"),
        "claude": DummyClient("claude"),
        "deepseek": DummyClient("deepseek"),
        "gemini": DummyClient("gemini"),
    }

    assigned = _assign_debate_roles(clients)

    assert assigned["macro"] is clients["claude"]
    assert assigned["micro"] is clients["deepseek"]
    assert assigned["crowd"] is clients["gemini"]


def test_debate_role_assignment_preserves_asymmetry_when_three_clients_exist() -> None:
    clients = {
        "claude": DummyClient("claude"),
        "deepseek": DummyClient("deepseek"),
        "gemini": DummyClient("gemini"),
    }

    assigned = _assign_debate_roles(clients)

    assert len({id(client) for client in assigned.values()}) == 3


def test_debate_role_assignment_reuses_client_only_when_needed() -> None:
    clients = {
        "claude": DummyClient("claude"),
        "deepseek": DummyClient("deepseek"),
    }

    assigned = _assign_debate_roles(clients)

    assert assigned["macro"] is clients["claude"]
    assert assigned["micro"] is clients["deepseek"]
    assert assigned["crowd"] is clients["claude"]


def test_single_unknown_client_plays_every_role_and_synthesizes() -> None:
    only = {"local": DummyClient("local")}

    assert all(c is only["local"] for c in _assign_debate_roles(only).values())
    assert _synthesis_chain(only) == [only["local"]]


def test_synthesis_chain_order() -> None:
    clients = {n: DummyClient(n) for n in ("openai", "gemini", "claude-cli", "claude")}

    assert [c.name for c in _synthesis_chain(clients)] == ["claude", "claude-cli", "gemini", "openai"]


def test_create_clients_reads_only_the_given_environment(monkeypatch) -> None:
    monkeypatch.setattr("llm.clients.shutil.which", lambda _name: None)   # no CLI bridge

    assert create_clients({}) == {}


def test_quota_errors_are_told_apart_from_other_cli_failures() -> None:
    assert is_claude_cli_quota_error("Error: usage limit reached, resets at 5pm")
    assert is_claude_cli_quota_error("HTTP 429 Too Many Requests")
    assert not is_claude_cli_quota_error("invalid flag --max-turns")
