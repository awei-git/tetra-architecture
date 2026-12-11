"""The debate's rounds, with recording stand-in clients: no provider SDK, no network, no database."""
from __future__ import annotations

import asyncio
import json
import unittest
from datetime import date, datetime, timezone

from llm.debate import (
    StaticSlices,
    _round1_initial_views,
    _round2_challenge,
    _round3_synthesis,
    run_debate,
    signal_ledger_sink,
)

AS_OF = date(2026, 4, 24)


class RecordingClient:
    def __init__(self, payload: dict | None = None, name: str = "recording", raw: str | None = None,
                 error: Exception | None = None) -> None:
        self.payload = payload or {"trades": []}
        self.name = name
        self.raw = raw
        self.error = error
        self.calls: list[dict[str, object]] = []

    async def generate(self, prompt: str, *, system: str, temperature: float) -> str:
        self.calls.append({"prompt": prompt, "system": system, "temperature": temperature})
        if self.error is not None:
            raise self.error
        return self.raw if self.raw is not None else json.dumps(self.payload)

    def get_stats(self) -> dict:
        return {"provider": self.name, "model": f"{self.name}-model", "requests": len(self.calls), "tokens": 0}


class DebateCoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_round1_keeps_persona_private_data_isolated(self) -> None:
        clients = {
            "macro": RecordingClient({"regime_view": "macro", "trades": []}),
            "micro": RecordingClient({"regime_view": "micro", "trades": []}),
            "crowd": RecordingClient({"regime_view": "crowd", "trades": []}),
        }
        macro_data = {"treasury_10y": "4.25%", "macro_secret": "macro-only"}
        micro_data = {"earnings_surprise": "8%", "micro_secret": "micro-only"}
        crowd_data = {"funding_rate": "0.05%", "crowd_secret": "crowd-only"}

        result = await _round1_initial_views(
            clients,
            macro_data,
            micro_data,
            crowd_data,
            book=[{"symbol": "XYZ", "weight": 0.1}],
            as_of=AS_OF,
        )

        self.assertEqual(set(result), {"macro", "micro", "crowd"})
        macro_prompt = str(clients["macro"].calls[0]["prompt"])
        micro_prompt = str(clients["micro"].calls[0]["prompt"])
        crowd_prompt = str(clients["crowd"].calls[0]["prompt"])

        self.assertIn("macro_secret", macro_prompt)
        self.assertNotIn("micro_secret", macro_prompt)
        self.assertNotIn("crowd_secret", macro_prompt)
        self.assertIn("micro_secret", micro_prompt)
        self.assertNotIn("macro_secret", micro_prompt)
        self.assertNotIn("crowd_secret", micro_prompt)
        self.assertIn("crowd_secret", crowd_prompt)
        self.assertNotIn("macro_secret", crowd_prompt)
        self.assertNotIn("micro_secret", crowd_prompt)
        # the shared book is the one thing every analyst sees
        for prompt in (macro_prompt, micro_prompt, crowd_prompt):
            self.assertIn('"symbol": "XYZ"', prompt)

    async def test_round1_strips_code_fences_and_records_a_failed_analyst(self) -> None:
        clients = {
            "macro": RecordingClient(raw='```json\n{"regime_view": "fenced", "trades": []}\n```'),
            "micro": RecordingClient(raw="not json at all"),
            "crowd": RecordingClient(error=TimeoutError("provider timed out")),
        }

        result = await _round1_initial_views(clients, {}, {}, {}, book=[], as_of=AS_OF)

        self.assertEqual(result["macro"]["regime_view"], "fenced")
        self.assertTrue(result["micro"]["regime_view"].startswith("analysis failed"))
        self.assertEqual(result["micro"]["trades"], [])
        self.assertIn("provider timed out", result["crowd"]["regime_view"])

    async def test_round2_shares_outputs_but_not_hidden_source_data(self) -> None:
        clients = {
            "macro": RecordingClient({"agreements": [], "disagreements": [], "revised_top3": []}),
            "micro": RecordingClient({"agreements": [], "disagreements": [], "revised_top3": []}),
            "crowd": RecordingClient({"agreements": [], "disagreements": [], "revised_top3": []}),
        }
        r1_results = {
            "macro": {"regime_view": "macro output", "trades": []},
            "micro": {"regime_view": "micro output", "trades": []},
            "crowd": {"regime_view": "crowd output", "trades": []},
        }

        await _round2_challenge(clients, r1_results, as_of=AS_OF)

        macro_prompt = str(clients["macro"].calls[0]["prompt"])
        self.assertIn("micro output", macro_prompt)
        self.assertIn("crowd output", macro_prompt)
        self.assertNotIn("earnings_surprise", macro_prompt)
        self.assertNotIn("funding_rate", macro_prompt)

    async def test_round3_synthesis_requires_complete_executable_trade_plans(self) -> None:
        client = RecordingClient(
            {
                "regime_consensus": "balanced",
                "trade_plans": [],
                "portfolio_actions": [],
                "key_conflicts": [],
                "risk_warnings": [],
                "weekly_watchlist": [],
            }
        )

        await _round3_synthesis(
            client,
            r1_results={"macro": {"trades": []}, "micro": {"trades": []}, "crowd": {"trades": []}},
            r2_results={"macro": {}, "micro": {}, "crowd": {}},
            book=[{"symbol": "XYZ", "weight": 0.1}],
            quant_signals={
                "risk": {
                    "annualized_vol": 0.2,
                    "var_95_1d": 10000,
                    "cvar_95_1d": 15000,
                    "expected_max_drawdown": 0.18,
                    "effective_n": 4.2,
                    "hhi": 0.31,
                },
                "factor_signals": [
                    {"symbol": "XYZ", "score": -0.2, "action": "sell", "coverage": 12}
                ],
            },
            as_of=AS_OF,
        )

        call = client.calls[0]
        prompt = str(call["prompt"])
        system = str(call["system"])
        self.assertIn("COMPLETE, EXECUTABLE trade plans", prompt)
        for leg in ('"sell_leg"', '"buy_leg"', '"hedge"', '"risk_management"'):
            self.assertIn(leg, prompt)
        self.assertIn("XYZ: score=-0.200 action=sell", prompt)
        self.assertIn("factor_action=sell", prompt)
        self.assertIn("HHI=0.31", prompt)
        self.assertIn("SYNTHESIS RULES", system)
        self.assertEqual(call["temperature"], 0.2)

    async def test_round3_walks_the_fallback_chain_until_valid_json(self) -> None:
        broken = RecordingClient(name="first", error=RuntimeError("429 quota"))
        garbled = RecordingClient(name="second", raw="I think the market will go up.")
        good = RecordingClient({"regime_consensus": "late cycle", "trade_plans": []}, name="third")
        unused = RecordingClient(name="fourth")

        result = await _round3_synthesis([broken, garbled, good, unused], {}, {}, [], {}, AS_OF)

        self.assertEqual(result["regime_consensus"], "late cycle")
        self.assertEqual([len(c.calls) for c in (broken, garbled, good, unused)], [1, 1, 1, 0])

    async def test_round3_reports_failure_when_every_provider_fails(self) -> None:
        chain = [RecordingClient(name="a", error=RuntimeError("down")),
                 RecordingClient(name="b", error=RuntimeError("still down"))]

        result = await _round3_synthesis(chain, {}, {}, [], {}, AS_OF)

        self.assertEqual(result["regime_consensus"], "synthesis failed")
        self.assertEqual(result["portfolio_actions"], [])
        self.assertIn("still down", result["risk_warnings"][0])


SYNTHESIS = {
    "regime_consensus": "late cycle, credit widening",
    "trade_plans": [{
        "id": "T1", "title": "rotate cyclicals into defensives", "confidence": 0.7, "time_horizon": "weeks",
        "sell_leg": {"symbol": "AAA", "action": "trim", "size": "30% of position", "entry_method": "market"},
        "buy_leg": {"symbol": "BBB", "size": "3% of book", "entry_method": "scale in over 3 days",
                    "entry_trigger": "immediate", "rationale": "factor alignment"},
        "hedge": {"instrument": "none", "details": "none", "cost": None, "purpose": ""},
        "risk_management": {"stop_loss": "x", "target": "y", "max_loss": "2%", "what_invalidates": "z"},
        "risk": "soft landing",
    }],
    "portfolio_actions": [{"symbol": "AAA", "action": "reduce", "urgency": "this_week",
                           "linked_trade": "T1", "reasoning": "r"}],
    "key_conflicts": [], "risk_warnings": [], "weekly_watchlist": [],
}


class RunDebateTests(unittest.IsolatedAsyncioTestCase):
    def clients(self) -> dict:
        r1 = {"regime_view": "v", "trades": [
            {"symbol": "CCC", "direction": "long", "confidence": "high", "time_horizon": "weeks"}]}
        return {
            "claude": RecordingClient(r1, name="claude"),
            "deepseek": RecordingClient(r1, name="deepseek"),
            "gemini": RecordingClient(r1, name="gemini"),
        }

    async def test_no_clients_is_a_status_not_an_error(self) -> None:
        result = await run_debate(StaticSlices(), {}, as_of=AS_OF)
        self.assertEqual(result, {"as_of": "2026-04-24", "status": "no_llm_clients"})

    async def test_end_to_end_with_static_slices_and_a_sink(self) -> None:
        clients = self.clients()
        # the synthesizer is the first of SYNTHESIS_ORDER: claude, which also plays macro
        replies = iter([json.dumps(clients["claude"].payload), json.dumps({"agreements": []}),
                        json.dumps(SYNTHESIS)])
        claude = clients["claude"]

        async def scripted(prompt, *, system, temperature):
            claude.calls.append({"prompt": prompt, "system": system, "temperature": temperature})
            return next(replies)
        claude.generate = scripted

        received = []
        slices = StaticSlices(macro_data={"ust_10y": 4.1}, micro_data={"eps_surprise": 0.06},
                              crowd_data={"funding": 0.0001}, book_rows=[{"symbol": "AAA", "weight": 0.2}],
                              quant={"factor_signals": [{"symbol": "AAA", "score": -0.3, "action": "sell",
                                                         "coverage": 40}]})
        known = datetime(2026, 4, 24, 21, 0, tzinfo=timezone.utc)
        result = await run_debate(slices, clients, as_of=AS_OF,
                                  sink=lambda as_of, payload, known_at: received.append((as_of, payload, known_at)),
                                  clock=lambda: known)

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["failures"], [])
        self.assertEqual(result["participants"], ["claude", "deepseek", "gemini"])
        self.assertEqual(result["synthesizer"], "claude,deepseek,gemini")   # the fallback chain
        self.assertEqual(result["synthesized_by"], "claude")                # who wrote it
        self.assertEqual(result["recording"], {"recorded": True, "signals": None, "attempt": None, "error": None})
        self.assertEqual(result["round1_trades"], 3)
        self.assertEqual(result["top_trades"], [{"id": "T1", "title": "rotate cyclicals into defensives",
                                                 "confidence": 0.7, "sell": "AAA", "buy": "BBB"}])
        self.assertEqual(len(claude.calls), 3)   # macro R1, macro R2, synthesis
        self.assertIn("AAA: score=-0.300 action=sell", str(claude.calls[2]["prompt"]))
        [(as_of, payload, known_at)] = received
        self.assertEqual((as_of, known_at), (AS_OF, known.isoformat()))
        self.assertEqual(set(payload), {"round1", "round2", "synthesis", "llm_stats", "status", "failures",
                                        "attribution", "independence", "conflict_rulings", "track_record",
                                        "deadline"})
        self.assertEqual(payload["status"], "success")
        self.assertEqual(payload["llm_stats"]["gemini"]["model"], "gemini-model")

    async def test_a_failing_sink_or_quant_source_does_not_fail_the_debate_but_is_reported(self) -> None:
        class NoQuant(StaticSlices):
            async def quant_signals(self, as_of):
                raise ConnectionError("model store down")

        def bad_sink(*_args):
            raise OSError("disk full")

        result = await run_debate(NoQuant(), self.clients(), as_of=AS_OF, sink=bad_sink)

        # the debate itself finished; the lost write makes the returned status degraded
        self.assertEqual(result["status"], "degraded")
        self.assertEqual(result["recording"], {"recorded": False, "signals": None, "attempt": None,
                                               "error": "OSError: disk full"})
        self.assertEqual([(f["round"], f["error_class"]) for f in result["failures"]], [("recording", "OSError")])

        # without a sink nothing is recorded, and that is not a failure
        result = await run_debate(StaticSlices(), self.clients(), as_of=AS_OF)
        self.assertEqual(result["status"], "success")
        self.assertIsNone(result["recording"]["recorded"])


def test_signal_ledger_sink_records_every_directional_call(tmp_path) -> None:
    signals, attempts = tmp_path / "signals.jsonl", tmp_path / "attempts.jsonl"
    r1 = {"regime_view": "v", "trades": [
        {"symbol": "CCC", "direction": "long", "confidence": "high", "time_horizon": "weeks"},
        {"symbol": "DDD", "direction": "avoid", "confidence": "low", "time_horizon": "days"}]}
    payload = {"round1": {"macro": r1}, "round2": {}, "synthesis": SYNTHESIS,
               "llm_stats": {"claude": {"model": "m"}}}

    wrote = signal_ledger_sink(signals, attempts)(AS_OF, payload, "2026-04-24T21:00:00+00:00")

    rows = [json.loads(line) for line in signals.read_text().splitlines()]
    assert wrote == {"signals": len(rows), "attempt": 1}
    assert {(r["symbol"], r["direction"]) for r in rows} >= {("CCC", "long"), ("AAA", "short"), ("BBB", "long")}
    assert "DDD" not in {r["symbol"] for r in rows}   # no direction: excluded, and the exclusion is logged
    [attempt] = [json.loads(line) for line in attempts.read_text().splitlines()]
    assert attempt["entrypoint"] == "llm.debate.run_debate"
    assert attempt["conclusion"]["excluded"] >= 1


def test_module_runs_without_an_event_loop_fixture() -> None:
    # run_debate is a plain coroutine: callers drive it with asyncio.run
    result = asyncio.run(run_debate(StaticSlices(), None, as_of=AS_OF))
    assert result["status"] == "no_llm_clients"
