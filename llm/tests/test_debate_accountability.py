"""What a debate run says about itself: status, failures, attribution, independence, conflict
rulings, track record, deadline and the ledger write. Stand-in clients and temp ledgers: no
provider SDK, no network, no database."""
from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import date

import pytest

from llm import debate
from llm.debate import StaticSlices, run_debate, signal_ledger_sink
from signal_eval import ledger

AS_OF = date(2026, 4, 24)
ROLES = ("macro", "micro", "crowd")
R1 = {"regime_view": "v", "trades": [
    {"symbol": "CCC", "direction": "long", "confidence": "high", "time_horizon": "weeks"}]}
R2 = {"agreements": [], "disagreements": [], "conviction_changes": [], "revised_top3": []}
SYNTHESIS = {
    "regime_consensus": "late cycle",
    "trade_plans": [{"id": "T1", "title": "rotate", "confidence": 0.7, "time_horizon": "weeks",
                     "sell_leg": {"symbol": "AAA"}, "buy_leg": {"symbol": "BBB"},
                     "hedge": {"instrument": "none"}}],
    "portfolio_actions": [{"symbol": "AAA", "action": "reduce"}],
    "key_conflicts": [
        {"topic": "rates path", "sided_with": "macro", "ruling": "curve data outweighs the narrative"},
        {"topic": "capex cycle", "sided_with": "none", "ruling": "no earnings data yet"},
        {"topic": "older format", "bull_case": "...", "bear_case": "..."},
    ],
    "risk_warnings": [], "weekly_watchlist": [],
}


class Stub:
    """A client that replays replies (JSON-able objects, raw strings, exceptions or coroutine
    functions), one per call; the last one repeats."""

    def __init__(self, name: str, *replies, model: str | None = None) -> None:
        self.name = name
        self.model = model or f"{name}-model"
        self.replies = list(replies) or [R1]
        self.calls: list[dict] = []

    async def generate(self, prompt: str, *, system: str, temperature: float) -> str:
        self.calls.append({"prompt": prompt, "system": system, "temperature": temperature})
        reply = self.replies[min(len(self.calls), len(self.replies)) - 1]
        if isinstance(reply, BaseException):
            raise reply
        if callable(reply):
            return await reply()
        return reply if isinstance(reply, str) else json.dumps(reply)

    def get_stats(self) -> dict:
        return {"provider": self.name, "model": self.model, "requests": len(self.calls), "tokens": 0,
                "timeout_seconds": 600.0}


@pytest.fixture()
def ledgers(monkeypatch, tmp_path):
    monkeypatch.delenv(debate.DEADLINE_ENV, raising=False)
    return tmp_path / "signals.jsonl", tmp_path / "attempts.jsonl"


def three_clients(claude_synthesis=SYNTHESIS):
    # claude plays macro and is the first synthesizer: its third call is the synthesis
    return {
        "claude": Stub("claude", R1, R2, claude_synthesis),
        "deepseek": Stub("deepseek", R1, R2, SYNTHESIS),
        "gemini": Stub("gemini", R1, R2, SYNTHESIS),
    }


def run(clients, ledgers=None, **kwargs):
    """One debate; with ``ledgers`` the payload goes to the signal ledger, and is returned too."""
    if ledgers is None:
        return asyncio.run(run_debate(StaticSlices(), clients, as_of=AS_OF, **kwargs))
    seen = []
    write = signal_ledger_sink(*ledgers)

    def sink(as_of, payload, known_at):
        seen.append(payload)
        return write(as_of, payload, known_at)

    result = asyncio.run(run_debate(StaticSlices(), clients, as_of=AS_OF, sink=sink, **kwargs))
    return result, seen[0]


# --- attribution ---------------------------------------------------------------------------

def test_clean_run_names_each_role_and_the_synthesizer(ledgers):
    result, payload = run(three_clients(), ledgers)

    assert result["status"] == "success" and result["failures"] == []
    assert result["attribution"]["roles"] == {
        "macro": {"client": "claude", "provider": "anthropic", "model": "claude-model"},
        "micro": {"client": "deepseek", "provider": "deepseek", "model": "deepseek-model"},
        "crowd": {"client": "gemini", "provider": "google", "model": "gemini-model"},
    }
    synthesis = result["attribution"]["synthesis"]
    assert result["synthesized_by"] == "claude" and synthesis["synthesized_by"]["provider"] == "anthropic"
    assert synthesis["chain"] == ["claude", "deepseek", "gemini"]
    assert [(a["client"], a["outcome"]) for a in synthesis["attempts"]] == [("claude", "ok")]
    assert result["synthesizer"] == "claude,deepseek,gemini"      # the chain, not the author
    assert payload["attribution"] == result["attribution"] and payload["status"] == "success"
    assert payload["llm_stats"]["gemini"]["timeout_seconds"] == 600.0


def test_fallback_synthesis_is_attributed_to_the_provider_that_wrote_it(ledgers):
    result, _ = run(three_clients(claude_synthesis=RuntimeError("429 quota " + "x" * 600)), ledgers)

    assert result["status"] == "degraded"
    assert result["synthesized_by"] == "deepseek"
    tried = result["attribution"]["synthesis"]["attempts"]
    assert [(a["client"], a["outcome"], a["error_class"]) for a in tried] == [
        ("claude", "failed", "RuntimeError"), ("deepseek", "ok", None)]      # gemini was never tried
    [failure] = result["failures"]
    assert failure["round"] == "synthesis" and failure["client"] == "claude"
    assert failure["error_class"] == "RuntimeError" and len(failure["message"]) == 300
    assert result["independence"]["synthesizer"] == {
        "client": "deepseek", "shares_client_with": ["micro"], "shares_provider_with": ["micro"],
        "shares_model_with": ["micro"]}


def test_the_attempt_log_carries_the_run_account_and_older_lines_still_verify(ledgers):
    signals, attempts = ledgers
    # a line in the older shape: no debate_run in its params
    old = ledger.append(str(attempts), [{"kind": "attempt", "entrypoint": "llm.debate.run_debate", "mode": "record",
                                         "params": {"run_id": "old", "extraction_version": "sig-extract-v1"}}])
    result, _ = run(three_clients(claude_synthesis=RuntimeError("boom: provider said something long")), ledgers)

    log = ledger.verify(ledger.read(str(attempts)))
    assert log[0]["hash"] == old[0]["hash"] and "debate_run" not in log[0]["params"]
    entry = log[1]
    assert result["recording"] == {"recorded": True, "signals": len(ledger.read(str(signals))),
                                   "attempt": entry["seq"], "error": None}
    account = entry["params"]["debate_run"]
    assert account["status"] == "degraded"
    assert account["attribution"] == result["attribution"]
    assert account["independence"] == result["independence"]
    assert account["failures"] == [{"round": "synthesis", "role": "synthesizer", "client": "claude",
                                    "error_class": "RuntimeError"}]      # no provider text in the chain
    assert account["conflict_rulings"] == {"conflicts": 3, "ruled": 1, "unruled": 2}
    assert entry["params"]["extraction_version"] == "sig-extract-v1"
    # signal records keep their shape: the role is in signal_type, the join is run_id
    sig = ledger.verify(ledger.read(str(signals)))
    assert {s["run_id"] for s in sig} == {entry["params"]["run_id"]}
    assert all("attribution" not in s for s in sig)


# --- status and failures -------------------------------------------------------------------

def test_one_failed_analyst_is_degraded_and_round2_leaves_a_marker(ledgers):
    clients = three_clients()
    clients["gemini"] = Stub("gemini", TimeoutError("crowd feed slow"), "not json")
    result, payload = run(clients, ledgers)

    assert result["status"] == "degraded"
    assert [(f["round"], f["role"], f["client"], f["error_class"]) for f in result["failures"]] == [
        ("round1", "crowd", "gemini", "TimeoutError"), ("round2", "crowd", "gemini", "JSONDecodeError")]
    assert payload["round1"]["crowd"]["regime_view"].startswith("analysis failed")
    assert payload["round2"]["crowd"]["error"].startswith("challenge failed")
    assert payload["round2"]["crowd"]["disagreements"] == []
    assert "error" not in payload["round2"]["macro"]
    assert "challenge failed" in clients["claude"].calls[2]["prompt"]      # the synthesizer is told


def test_no_synthesis_is_failed():
    clients = {n: Stub(n, R1, R2, RuntimeError("down")) for n in ("claude", "deepseek", "gemini")}
    result = run(clients)

    assert result["status"] == "failed" and result["synthesized_by"] is None
    assert result["regime_consensus"] == "synthesis failed"
    assert [f["client"] for f in result["failures"]] == ["claude", "deepseek", "gemini"]


def test_no_round1_view_at_all_is_failed_even_if_a_synthesis_came_back():
    clients = {n: Stub(n, RuntimeError("no view"), R2, SYNTHESIS) for n in ("claude", "deepseek", "gemini")}
    result = run(clients)

    assert result["status"] == "failed" and result["synthesized_by"] == "claude"


# --- the ledger write is confirmed ---------------------------------------------------------

def test_a_broken_ledger_is_reported_and_degrades_the_run(ledgers):
    signals, attempts = ledgers
    signals.write_text('{"seq": 1, "prev_hash": "not-the-genesis", "hash": "bad"}\n')
    result, payload = run(three_clients(), ledgers)

    assert result["recording"]["recorded"] is False and result["recording"]["signals"] is None
    assert result["recording"]["error"].startswith("LedgerError: hash chain broken")
    assert result["status"] == "degraded"
    assert result["failures"][-1]["round"] == "recording"
    assert result["failures"][-1]["error_class"] == "LedgerError"
    assert not attempts.exists()
    assert payload["status"] == "success"      # the payload was built before the ledger write


def test_read_back_catches_a_write_that_did_not_land(ledgers, monkeypatch):
    from signal_eval import record

    signals, _ = ledgers
    real_append = ledger.append

    def lossy_append(path, records):
        out = real_append(path, records)
        if path == str(signals):      # the file loses its last line after the append returned
            lines = signals.read_text().splitlines()
            signals.write_text("\n".join(lines[:-1]) + "\n")
        return out

    monkeypatch.setattr(record.ledger, "append", lossy_append)
    result, _ = run(three_clients(), ledgers)

    assert result["recording"]["recorded"] is False
    assert "read-back" in result["recording"]["error"]
    assert result["status"] == "degraded"


# --- the run's deadline --------------------------------------------------------------------

def test_deadline_abandons_the_call_in_flight_and_skips_the_rest():
    async def slow():
        await asyncio.sleep(5)
        return json.dumps(R1)

    clients = three_clients()
    clients["claude"] = Stub("claude", slow)
    result = run(clients, deadline_seconds=0.05)

    assert result["status"] == "failed"
    assert result["deadline"] == {"seconds": 0.05, "exceeded": True}
    assert {f["error_class"] for f in result["failures"]} == {"DebateDeadlineExceeded"}
    assert len(result["failures"]) == 3 + 3 + 3      # every round-1, round-2 and synthesis call
    assert "abandoned" in result["failures"][0]["message"] and "skipped" in result["failures"][1]["message"]
    assert [len(c.calls) for c in clients.values()] == [1, 0, 0]
    outcomes = [a["outcome"] for a in result["attribution"]["synthesis"]["attempts"]]
    assert outcomes == ["skipped", "skipped", "skipped"]


def test_a_client_timeout_before_the_deadline_is_not_blamed_on_the_deadline():
    clients = three_clients()
    clients["gemini"] = Stub("gemini", TimeoutError("provider timed out"), R2)
    result = run(clients, deadline_seconds=60)

    assert result["deadline"] == {"seconds": 60.0, "exceeded": False}
    assert [f["error_class"] for f in result["failures"]] == ["TimeoutError"]


def test_deadline_resolution(monkeypatch):
    monkeypatch.delenv(debate.DEADLINE_ENV, raising=False)
    assert debate._resolve_deadline_seconds(None) == debate.DEFAULT_DEBATE_DEADLINE_SECONDS == 1500.0
    monkeypatch.setenv(debate.DEADLINE_ENV, "900")
    assert debate._resolve_deadline_seconds(None) == 900.0
    assert debate._resolve_deadline_seconds(30) == 30.0      # the argument wins
    monkeypatch.setenv(debate.DEADLINE_ENV, "0")
    assert debate._resolve_deadline_seconds(None) is None      # 0 turns the bound off
    monkeypatch.setenv(debate.DEADLINE_ENV, "soon")
    assert debate._resolve_deadline_seconds(None) == 1500.0


# --- independence --------------------------------------------------------------------------

def independence(*names):
    clients = {n: Stub(n) for n in names}
    assigned = debate._assign_debate_roles(clients)
    chain = debate._synthesis_chain(clients)
    attribution = debate._attribution(assigned, chain, {"synthesized_by": debate._identity(chain[0]), "attempts": []})
    return debate._independence(attribution)


def test_three_vendors_are_independent_and_the_synthesizer_overlap_is_flagged():
    summary = independence("claude", "deepseek", "gemini")
    assert (summary["distinct_clients"], summary["distinct_providers"], summary["distinct_models"]) == (3, 3, 3)
    assert summary["shared"] == {"client": {}, "provider": {}, "model": {}}
    assert summary["analysts_fully_independent"] is True
    assert summary["synthesizer"]["shares_client_with"] == ["macro"]      # claude is both


def test_two_clients_share_a_role_and_api_plus_cli_share_a_vendor():
    two = independence("claude", "deepseek")
    assert (two["distinct_clients"], two["distinct_providers"]) == (2, 2)
    assert two["shared"]["client"] == {"claude": ["crowd", "macro"]}
    assert two["analysts_fully_independent"] is False

    same_vendor = independence("claude", "claude-cli", "deepseek")
    assert same_vendor["distinct_clients"] == 3 and same_vendor["distinct_providers"] == 2
    assert same_vendor["shared"]["client"] == {}
    assert same_vendor["shared"]["provider"] == {"anthropic": ["crowd", "macro"]}
    assert same_vendor["analysts_fully_independent"] is False
    assert same_vendor["synthesizer"]["shares_provider_with"] == ["macro", "crowd"]

    one = independence("openai")
    assert one["distinct_clients"] == 1 and one["shared"]["model"] == {"openai-model": ["crowd", "macro", "micro"]}


def test_role_assignment_and_synthesis_order_are_unchanged():
    assert debate.DEBATE_ROLE_PREFERENCE == {
        "macro": ["claude", "openai", "gemini", "deepseek", "claude-cli"],
        "micro": ["deepseek", "openai", "gemini", "claude", "claude-cli"],
        "crowd": ["gemini", "deepseek", "openai", "claude", "claude-cli"],
    }
    assert debate.SYNTHESIS_ORDER == ["claude", "claude-cli", "deepseek", "gemini", "openai"]


# --- the ruling on a conflict --------------------------------------------------------------

def test_conflict_rulings_are_counted_per_conflict():
    result = run(three_clients())

    rulings = result["conflict_rulings"]
    assert (rulings["conflicts"], rulings["ruled"], rulings["unruled"]) == (3, 1, 2)
    assert result["unruled_conflicts"] == 2 and result["key_conflicts"] == 3
    assert [(i["sided_with"], i["ruled"]) for i in rulings["items"]] == [
        ("macro", True), ("none", False), (None, False)]
    assert result["status"] == "success"      # reported, never a reason to fail


def test_a_side_without_a_reason_is_not_a_ruling():
    rulings = debate._conflict_rulings({"key_conflicts": [
        {"topic": "t", "sided_with": "Quant", "ruling": "  "}, {"topic": "u", "sided_with": "micro", "ruling": "r"},
        "not a dict"]})
    assert [i["ruled"] for i in rulings["items"]] == [False, True, False]
    assert debate._conflict_rulings({"regime_consensus": "synthesis failed"})["conflicts"] == 0


def test_the_synthesis_prompt_asks_for_the_ruling():
    clients = three_clients()
    run(clients)
    prompt = clients["claude"].calls[2]["prompt"]
    assert '"sided_with": "macro" | "micro" | "crowd" | "quant" | "none"' in prompt
    assert '"ruling": ' in prompt


# --- the track-record slot -----------------------------------------------------------------

# sha256 of the three round-1 prompts (macro, micro, crowd, joined by \x1e) for the inputs
# below, computed with the code as it was before the track-record parameter existed. Update it
# only together with a deliberate change of the round-1 prompt.
ROUND1_PROMPTS_SHA256 = "129378c93ea906e54e4366675e93eb0f03fe676622273b76fd6377067bd47ab0"
MACRO, MICRO, CROWD = {"ust_10y": 4.25, "note": "macro-only"}, {"eps_surprise": 0.08}, {"funding": 0.0005}
BOOK = [{"symbol": "XYZ", "weight": 0.1}]


def round1_prompts(**kwargs):
    clients = {r: Stub(r, {"trades": []}) for r in ROLES}
    asyncio.run(debate._round1_initial_views(clients, MACRO, MICRO, CROWD, BOOK, AS_OF, **kwargs))
    return [clients[r].calls[0]["prompt"] for r in ROLES]


def test_round1_prompts_are_byte_identical_when_no_track_record_is_given():
    for kwargs in ({}, {"track_record_ctx": ""}, {"track_record_ctx": {}}, {"deadline": None, "failures": []}):
        digest = hashlib.sha256("\x1e".join(round1_prompts(**kwargs)).encode()).hexdigest()
        assert digest == ROUND1_PROMPTS_SHA256, kwargs


def test_each_analyst_sees_only_its_own_track_record():
    macro, micro, crowd = round1_prompts(track_record_ctx={"macro": "MACRO RECORD", "micro": "MICRO RECORD"})
    assert "\nMACRO RECORD\n" in macro and "MICRO RECORD" not in macro
    assert "MICRO RECORD" in micro and "MACRO RECORD" not in micro
    assert "RECORD" not in crowd
    assert hashlib.sha256("\x1e".join([macro, micro, crowd]).encode()).hexdigest() != ROUND1_PROMPTS_SHA256


def test_the_payload_says_whether_a_track_record_was_fed(ledgers):
    assert run(three_clients())["track_record"] == {"supplied": False, "sha256": None}

    blocks = {"macro": "MACRO RECORD"}
    clients = three_clients()
    result, payload = run(clients, ledgers, track_record=blocks)
    expected = hashlib.sha256(json.dumps(blocks, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    assert result["track_record"] == {"supplied": True, "sha256": expected}
    assert payload["track_record"] == result["track_record"]
    assert "MACRO RECORD" in clients["claude"].calls[0]["prompt"]
    assert "MACRO RECORD" not in clients["deepseek"].calls[0]["prompt"]
