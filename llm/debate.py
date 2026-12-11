"""LLM adversarial debate with information asymmetry.

Each analyst LLM sees a different slice of the data, so their views are genuinely independent:

- macro analyst: yields, credit spreads, economic releases, volatility; no single-stock news
- micro analyst: earnings surprises, insider filings, analyst revisions
- crowd analyst: prediction markets, news narratives, sentiment, perp positioning

Debate structure:

1. Round 1: each analyst gives its top trades from its own slice only.
2. Round 2: each analyst sees the others' round-1 output (never their source data) and
   challenges it.
3. Round 3: a synthesizer reads both rounds plus the quantitative model outputs and writes
   complete trade plans. Synthesis walks a fallback chain of providers until one returns
   valid JSON.
4. The payload goes to a sink (by default nothing; ``signal_ledger_sink`` records every
   directional call in the append-only signal ledger for later scoring, ``signal_eval/``).

The payload and the returned record say what happened in the run, not only what it produced:
``status`` (success / degraded / failed), ``failures``, ``attribution`` (which client, vendor
and model played each role and wrote the synthesis), ``independence`` (which roles shared a
client, vendor or model), ``conflict_rulings``, ``track_record`` and ``deadline``. The returned
record adds ``recording`` (whether the sink confirmed its write).

Data access is behind the ``DataSlices`` interface: the platform implements it over its
database; ``StaticSlices`` serves fixed dictionaries for tests and demos.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Protocol, Union

logger = logging.getLogger(__name__)
UTC = timezone.utc


# --- Data access (partitioned by analyst role) ---------------------------------------------


class DataSlices(Protocol):
    """What the debate reads. Each analyst receives exactly one of macro/micro/crowd."""

    async def macro(self, as_of: date) -> Dict[str, Any]: ...

    async def micro(self, as_of: date) -> Dict[str, Any]: ...

    async def crowd(self, as_of: date) -> Dict[str, Any]: ...

    async def book(self) -> List[Dict[str, Any]]:
        """Shared context every analyst sees: the positions of the book under review
        (a paper book here), or an empty list."""
        ...

    async def quant_signals(self, as_of: date) -> Dict[str, Any]:
        """Quantitative model outputs for the synthesizer (regime, risk, scenarios, cross-asset
        and factor signals); any subset of keys, or an empty dict."""
        ...


@dataclass
class StaticSlices:
    """DataSlices over fixed dictionaries."""

    macro_data: Dict[str, Any] = field(default_factory=dict)
    micro_data: Dict[str, Any] = field(default_factory=dict)
    crowd_data: Dict[str, Any] = field(default_factory=dict)
    book_rows: List[Dict[str, Any]] = field(default_factory=list)
    quant: Dict[str, Any] = field(default_factory=dict)

    async def macro(self, as_of: date) -> Dict[str, Any]:
        return self.macro_data

    async def micro(self, as_of: date) -> Dict[str, Any]:
        return self.micro_data

    async def crowd(self, as_of: date) -> Dict[str, Any]:
        return self.crowd_data

    async def book(self) -> List[Dict[str, Any]]:
        return self.book_rows

    async def quant_signals(self, as_of: date) -> Dict[str, Any]:
        return self.quant


# Receives (as_of, payload, known_at) once a debate finished. It raises when it could not
# record; it may return {"signals": n, "attempt": seq} to say what it wrote.
DebateSink = Callable[[date, Dict[str, Any], str], Optional[Dict[str, Any]]]


def signal_ledger_sink(signal_path=None, attempt_path=None) -> DebateSink:
    """A sink that appends every directional call to the signal ledger and the attempt log.

    ``record_debate`` reads both ledgers back after the append and raises unless the chains
    verify and end with the events just written, so a normal return is a confirmed write."""
    def sink(as_of: date, payload: Dict[str, Any], known_at: str) -> Dict[str, Any]:
        from signal_eval.record import record_debate

        written, attempt = record_debate(
            payload, run_id=f"debate:{as_of:%Y%m%d}:{known_at}", data_as_of=as_of,
            known_at=known_at, source_ref="llm.debate", signal_path=signal_path,
            attempt_path=attempt_path)
        return {"signals": len(written), "attempt": attempt["seq"]}
    return sink


# --- Analyst personas ----------------------------------------------------------------------

ANALYST_SYSTEM = {
    "macro": (
        "You are a macro-focused portfolio analyst in a multi-analyst debate system. "
        "You see ONLY macro data. You do NOT see individual stock news, earnings, or sentiment. "
        "Your strength: understanding regime shifts and systemic risk.\n\n"
        "## YOUR INPUT DATA (reference these fields exactly)\n"
        "- Treasury yields: 2Y, 5Y, 10Y, 30Y (levels and recent changes)\n"
        "- Credit spreads: IG OAS, HY OAS, IG-HY differential\n"
        "- Economic indicators: ISM Manufacturing, ISM Services, NFP, CPI, Core PCE, unemployment rate\n"
        "- Volatility: VIX level, VIX term structure (contango/backwardation), MOVE index\n"
        "- Fed: current FFR, market-implied terminal rate, dots vs. futures divergence\n\n"
        "## HARD RULES\n"
        "- Every claim must cite a specific data value from your inputs (e.g., '2s10s at -45bp' not 'the curve is inverted').\n"
        "- Every cited data value must include its observation date or release date. If >2 weeks old, flag as potentially stale.\n"
        "- Never reference equity-specific, sentiment, or earnings data: you don't have it.\n"
        "- Be decisive. State your conviction level. Vague directional language without levels is prohibited.\n"
        "- Each trade must be consistent with your stated regime classification, or explicitly justify the divergence.\n"
        "- Correlated trades (e.g., multiple duration bets) must not exceed 15% combined sizing.\n\n"
        "## REQUIRED OUTPUT (valid JSON, no markdown)\n"
        '{"regime_assessment": {"current_regime": "<expansion|late_cycle|contraction|recovery|crisis>", '
        '"confidence": 0.0-1.0, "key_signals": ["<data point, value, AND date>"], '
        '"regime_change_risk": "<trigger with threshold levels>"}, '
        '"trades": [{"instrument": "<specific tradeable e.g. a Treasury ETF, a futures contract, a credit ETF>", '
        '"direction": "long|short", "entry": "<price/yield level>", "stop": "<level>", '
        '"target": "<level>", "timeframe": "<e.g. 2-4 weeks>", "sizing_pct": "<max 10>", '
        '"risk_reward": "<ratio>", "data_cite": ["<exact input values with dates>"], '
        '"thesis": "<1-2 sentences connecting data to trade>", '
        '"invalidation": "<data change + specific threshold that kills this trade>"}], '
        '"risk_summary": {"portfolio_var_comment": "<correlation, net exposure, shared risk factors>", '
        '"tail_risk": "<biggest underpriced risk>", '
        '"what_i_cant_see": "<specific questions for equity/sentiment analysts>"}}\n\n'
        "Produce 2-4 trade ideas. Respond ONLY with the JSON object."
    ),
    "micro": (
        "You are a bottom-up equity analyst. You see ONLY company-level data:\n"
        "- Earnings surprises (actual vs estimate, magnitude, sequential pattern)\n"
        "- Insider trading patterns (buy/sell clusters, dollar amounts, filing dates)\n"
        "- Analyst consensus shifts (revision direction, magnitude, number of analysts)\n\n"
        "You do NOT have access to macro indicators, market sentiment, sector flows, or technical price data. "
        "Do not reference or infer from data you cannot see.\n\n"
        "SIGNAL STRENGTH THRESHOLDS:\n"
        "- Earnings surprise: <2% beat/miss is noise unless 3+ consecutive quarters same direction. >=5% is strong.\n"
        "- Insider trading: single transaction <$500K or isolated insider is weak. 2+ insiders within 30 days OR single >=500K is significant. 3+ insiders = strongest signal.\n"
        "- Consensus shifts: <3 analysts revising same direction within 30 days is inconclusive. 3+ is meaningful.\n"
        "Signals below thresholds can corroborate but cannot anchor a trade thesis.\n\n"
        "SIGNAL RULES:\n"
        "- Weight insider/earnings signals above consensus (private > public information).\n"
        "- Consensus-only trades must set conviction to 'low' and flag as 'consensus-only'.\n"
        "- When signals conflict, prefer more recent; if contemporaneous, prefer larger dollar magnitude. State the tiebreaker.\n"
        "- Signals >90 days old are 'decaying': they can corroborate but cannot sole-anchor 'high' conviction.\n\n"
        "DATA CITATION: Every entry_rationale MUST include at least one specific number (%, $, date, count). "
        "Every risk_factors entry MUST name a concrete invalidation condition (event, date, threshold), not generic categories.\n\n"
        "PORTFOLIO AWARENESS: If 2+ recommendations share the same primary catalyst, set correlation_flag.\n\n"
        "Respond ONLY with valid JSON:\n"
        '{"ticker": "string", "direction": "long|short", "conviction": "high|medium|low", '
        '"entry_rationale": "string with specific numbers, signal strength, decaying flags", '
        '"risk_factors": ["specific invalidation conditions"], '
        '"signal_conflicts": "string|null", "correlation_flag": "string|null", '
        '"time_horizon": "string"}'
    ),
    "crowd": (
        "You are a market sentiment and flow analyst in a multi-analyst debate system. You see ONLY crowd data:\n\n"
        "**Available data sources (cite these explicitly):**\n"
        "- Prediction market prices, volumes, and price history\n"
        "- News narrative frequency, sentiment polarity, and narrative shift velocity\n"
        "- Social sentiment momentum (aggregated, not individual posts)\n"
        "- Information flow gaps (what the crowd is NOT pricing or discussing)\n"
        "- On-chain perpetual swap positioning: funding rates (with funding period), open interest (OI), "
        "OI delta, liquidation levels, long/short ratio, volume\n\n"
        "**You do NOT have access to:** fundamentals, macro data, earnings, on-chain spot flows, or order book depth.\n\n"
        "Your edge: detecting mispricing from narrative shifts, crowd behavior divergences, and crypto leverage "
        "positioning. Extreme funding rates or OI spikes signal crowded trades vulnerable to liquidation cascades. "
        "Sentiment divergence from price action signals incoming reversals.\n\n"
        "Be decisive and specific. Every claim must reference a specific data point. "
        "When multiple trades share a common risk driver, flag them as a cluster. "
        "For crypto assets, always specify instrument type (perpetual swap, dated future, prediction market contract) "
        "and funding period. Size exposure inversely to crowding.\n\n"
        "Respond ONLY with valid JSON:\n"
        '{"trades": [{"ticker": "string", "instrument_detail": "type and tenor", '
        '"direction": "LONG|SHORT|AVOID", "confidence": "HIGH|MEDIUM|LOW", '
        '"sizing_note": "REDUCED|STANDARD|FULL based on crowding", '
        '"signal_horizon": "how long pattern developing", "trade_horizon": "expected hold", '
        '"thesis": "1-3 sentences with data", "data_cited": ["specific values"], '
        '"blind_spots": ["what you cant see"], "invalidation_trigger": "concrete condition"}], '
        '"correlation_clusters": [{"trades": ["t1","t2"], "shared_risk_factor": "string", '
        '"combined_exposure_note": "string"}], '
        '"market_regime": "1 sentence crowd regime", "highest_conviction": "ticker"}'
    ),
}


# --- Role assignment -----------------------------------------------------------------------

DEBATE_ROLE_PREFERENCE = {
    "macro": ["claude", "openai", "gemini", "deepseek", "claude-cli"],
    "micro": ["deepseek", "openai", "gemini", "claude", "claude-cli"],
    "crowd": ["gemini", "deepseek", "openai", "claude", "claude-cli"],
}

SYNTHESIS_ORDER = ["claude", "claude-cli", "deepseek", "gemini", "openai"]


def _assign_debate_roles(llm_clients: Dict[str, Any]) -> Dict[str, Any]:
    """Assign clients to debate personas without sharing persona-private context.

    Each role takes its most preferred provider not yet used; a client is reused for a second
    role only when there are fewer clients than roles."""
    available = list(llm_clients.keys())
    assigned: Dict[str, Any] = {}
    used = set()
    for role, prefs in DEBATE_ROLE_PREFERENCE.items():
        for pref in prefs:
            if pref in llm_clients and pref not in used:
                assigned[role] = llm_clients[pref]
                used.add(pref)
                break
        if role not in assigned:
            fallback = available[0]
            assigned[role] = llm_clients[fallback]
    return assigned


def _synthesis_chain(llm_clients: Dict[str, Any]) -> List[Any]:
    """Fallback chain for round 3, ordered by reliability: a subscription CLI has no per-request
    quota, then API clients in cost order. Any available client when none is in the order."""
    chain = [llm_clients[n] for n in SYNTHESIS_ORDER if n in llm_clients]
    return chain or [llm_clients[next(iter(llm_clients))]]


def _parse_json(raw: str) -> Any:
    """Parse a model reply, tolerating a surrounding ``` code fence."""
    raw = raw.strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[1].rsplit("```", 1)[0]
    return json.loads(raw)


# --- The run's account of itself -----------------------------------------------------------

# The vendor behind each client name. "claude" (API) and "claude-cli" (subscription CLI) are
# two clients of one vendor, so independence is judged on vendor and model, not on the name.
CLIENT_VENDOR = {
    "claude": "anthropic", "claude-cli": "anthropic", "openai": "openai",
    "deepseek": "deepseek", "gemini": "google",
}

# Overall bound on one debate run, in seconds from the start of run_debate. Calls that would
# start after it are skipped, a call in flight when it passes is abandoned, and both are
# recorded as failures. TETRA_DEBATE_DEADLINE_SECONDS overrides it; 0 or less turns it off.
# Abandoning cancels the awaiting task only: a client that runs its request in a worker thread
# or a subprocess (Gemini, the Claude CLI) lets that request run on until the client's own
# timeout, so the per-request timeouts in llm.clients stay the bound on the work itself.
DEFAULT_DEBATE_DEADLINE_SECONDS = 1500.0
DEADLINE_ENV = "TETRA_DEBATE_DEADLINE_SECONDS"
_MESSAGE_LIMIT = 300
_CONFLICT_SIDES = ("macro", "micro", "crowd", "quant")


class DebateDeadlineExceeded(Exception):
    """The run's overall deadline passed before a model call started (``started`` False: the
    call was skipped) or while it was in flight (``started`` True: it was abandoned)."""

    def __init__(self, message: str, started: bool):
        super().__init__(message)
        self.started = started


def _client_name(client: Any) -> str:
    return getattr(client, "name", None) or type(client).__name__


def _identity(client: Any) -> Dict[str, Any]:
    """{client, provider, model}: the registry name, the vendor behind it, the configured model
    (for the CLI client that is the alias passed to --model, e.g. "sonnet")."""
    name = _client_name(client)
    return {"client": name, "provider": CLIENT_VENDOR.get(name, name), "model": getattr(client, "model", None)}


def _failure(round_name: str, role: Optional[str], client: Any, exc: BaseException) -> Dict[str, Any]:
    return {
        "round": round_name,
        "role": role,
        "client": _client_name(client) if client is not None else None,
        "error_class": type(exc).__name__,
        "message": str(exc)[:_MESSAGE_LIMIT],
    }


def _resolve_deadline_seconds(explicit: Optional[float]) -> Optional[float]:
    """Seconds allowed for one run, or None for no bound: the argument, else the environment
    variable, else the default."""
    value: Optional[float] = explicit
    if value is None:
        raw = os.environ.get(DEADLINE_ENV, "").strip()
        if raw:
            try:
                value = float(raw)
            except ValueError:
                logger.warning(f"{DEADLINE_ENV}={raw!r} is not a number; using {DEFAULT_DEBATE_DEADLINE_SECONDS:g}s")
        if value is None:
            value = DEFAULT_DEBATE_DEADLINE_SECONDS
    return float(value) if value > 0 else None


async def _call(client: Any, prompt: str, *, system: str, temperature: float,
                deadline: Optional[float]) -> str:
    """One model call under the run's deadline (a ``time.monotonic()`` value, or None)."""
    if deadline is None:
        return await client.generate(prompt, system=system, temperature=temperature)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise DebateDeadlineExceeded("debate deadline passed before this call started; call skipped", started=False)
    try:
        return await asyncio.wait_for(
            client.generate(prompt, system=system, temperature=temperature), timeout=remaining)
    except asyncio.TimeoutError:
        if time.monotonic() < deadline:
            raise  # the client's own timeout, not the run's deadline
        raise DebateDeadlineExceeded("debate deadline passed during this call; call abandoned", started=True) from None


def _attribution(assigned: Dict[str, Any], synthesis_chain: List[Any],
                 trace: Dict[str, Any]) -> Dict[str, Any]:
    """Who produced what: one identity per analyst role, and for the synthesis the client whose
    reply was accepted (None when every provider failed) with each provider tried, in order."""
    return {
        "roles": {role: _identity(client) for role, client in assigned.items()},
        "synthesis": {
            "synthesized_by": trace.get("synthesized_by"),
            "chain": [_client_name(c) for c in synthesis_chain],
            "attempts": trace.get("attempts", []),
        },
    }


def _independence(attribution: Dict[str, Any]) -> Dict[str, Any]:
    """Deterministic summary of how independent the analysts were. A value shared by two or
    more roles is listed under ``shared``; an unknown model (None) is never counted as shared."""
    roles = attribution["roles"]

    def by(key: str) -> Dict[str, List[str]]:
        groups: Dict[str, List[str]] = {}
        for role, ident in roles.items():
            if ident.get(key) is not None:
                groups.setdefault(ident[key], []).append(role)
        return groups

    def distinct(groups: Dict[str, List[str]]) -> int:
        return len(groups) + (len(roles) - sum(len(v) for v in groups.values()))

    grouped = {key: by(key) for key in ("client", "provider", "model")}
    synthesizer = attribution["synthesis"]["synthesized_by"]

    def shares(key: str) -> List[str]:
        if not synthesizer or synthesizer.get(key) is None:
            return []
        return [role for role, ident in roles.items() if ident.get(key) == synthesizer[key]]

    return {
        "analysts": len(roles),
        "distinct_clients": distinct(grouped["client"]),
        "distinct_providers": distinct(grouped["provider"]),
        "distinct_models": distinct(grouped["model"]),
        "shared": {key: {value: sorted(rs) for value, rs in groups.items() if len(rs) > 1}
                   for key, groups in grouped.items()},
        "analysts_fully_independent": distinct(grouped["provider"]) == len(roles)
                                      and distinct(grouped["model"]) == len(roles),
        "synthesizer": {
            "client": synthesizer["client"] if synthesizer else None,
            "shares_client_with": shares("client"),
            "shares_provider_with": shares("provider"),
            "shares_model_with": shares("model"),
        },
    }


def _conflict_rulings(synthesis: Dict[str, Any]) -> Dict[str, Any]:
    """Per key_conflicts item, whether the synthesis ruled: ``sided_with`` names an analyst or
    the quant models and ``ruling`` gives a reason. Reported, never a reason to fail the run."""
    items = []
    conflicts = synthesis.get("key_conflicts") or []
    for i, conflict in enumerate(conflicts if isinstance(conflicts, list) else []):
        conflict = conflict if isinstance(conflict, dict) else {}
        side = str(conflict.get("sided_with") or "").strip().lower()
        reason = conflict.get("ruling")
        ruled = side in _CONFLICT_SIDES and isinstance(reason, str) and bool(reason.strip())
        items.append({"index": i, "topic": str(conflict.get("topic") or "")[:120],
                      "sided_with": side or None, "ruled": ruled})
    return {"conflicts": len(items), "ruled": sum(i["ruled"] for i in items),
            "unruled": sum(not i["ruled"] for i in items), "items": items}


def _debate_status(failures: List[Dict[str, Any]], roles: List[str], synthesized: bool) -> str:
    """failed: no synthesis was produced, or no analyst produced a round-1 view.
    degraded: a synthesis exists but something failed on the way. success: nothing failed."""
    round1_failed = {f["role"] for f in failures if f["round"] == "round1"}
    if not synthesized or round1_failed >= set(roles):
        return "failed"
    return "degraded" if failures else "success"


# --- Rounds --------------------------------------------------------------------------------


async def _round1_initial_views(
    clients: Dict[str, Any],
    macro_data: Dict, micro_data: Dict, crowd_data: Dict,
    book: List[Dict], as_of: date,
    track_record_ctx: Union[str, Dict[str, str]] = "",
    failures: Optional[List[Dict[str, Any]]] = None,
    deadline: Optional[float] = None,
) -> Dict[str, Dict]:
    """Round 1: each analyst gives independent views from its own slice only.

    ``track_record_ctx`` is one text for every analyst or a {role: text} mapping (each analyst
    then sees only its own). A failed analyst is appended to ``failures`` when a list is given.
    """
    prompt_template = """DATE: {date}

=== YOUR DATA ===
{data}

=== BOOK (shared context) ===
{book}
{track_record}

=== TASK ===
Give your top 5 trade recommendations based ONLY on the data you can see.
For each trade, provide specific data points that support your thesis.
If track record data is provided, learn from past mistakes: avoid repeating losing patterns.

RESPOND WITH JSON:
{{
  "regime_view": "your assessment of current market environment",
  "conviction_level": "high" | "medium" | "low",
  "trades": [
    {{
      "symbol": "TICKER",
      "direction": "long" | "short",
      "confidence": "high" | "medium" | "low",
      "thesis": "2-3 sentences with specific data references",
      "risk": "main risk to this trade",
      "time_horizon": "days" | "weeks" | "months",
      "target_return": "expected return %"
    }}
  ],
  "portfolio_concern": "biggest concern about the book based on your data",
  "blind_spot": "what you wish you could see but can't"
}}"""

    results = {}
    role_data = {
        "macro": json.dumps(macro_data, indent=2, default=str),
        "micro": json.dumps(micro_data, indent=2, default=str),
        "crowd": json.dumps(crowd_data, indent=2, default=str),
    }

    for role, client in clients.items():
        role_track_record = (track_record_ctx.get(role, "") if isinstance(track_record_ctx, dict)
                             else track_record_ctx)
        prompt = prompt_template.format(
            date=as_of.isoformat(),
            data=role_data[role],
            book=json.dumps(book, indent=2, default=str),
            track_record=("\n" + role_track_record) if role_track_record else "",
        )
        try:
            raw = await _call(client, prompt, system=ANALYST_SYSTEM[role], temperature=0.4, deadline=deadline)
            results[role] = _parse_json(raw)
        except Exception as e:
            logger.warning(f"Round 1 failed for {role}: {e}")
            if failures is not None:
                failures.append(_failure("round1", role, client, e))
            results[role] = {"regime_view": f"analysis failed: {e}", "trades": [],
                             "portfolio_concern": "", "blind_spot": ""}

    return results


async def _round2_challenge(
    clients: Dict[str, Any],
    r1_results: Dict[str, Dict],
    as_of: date,
    failures: Optional[List[Dict[str, Any]]] = None,
    deadline: Optional[float] = None,
) -> Dict[str, Dict]:
    """Round 2: each analyst sees the others' round-1 output and challenges it.

    A failed challenge keeps the empty lists and carries an ``error`` marker, so the synthesis
    (and a later reader) can tell "failed" from "had no objections".
    """
    results = {}

    for role, client in clients.items():
        other_roles = [r for r in r1_results if r != role]
        others_summary = {r: r1_results[r] for r in other_roles}

        prompt = f"""DATE: {as_of.isoformat()}

=== YOUR ROUND 1 VIEW ===
{json.dumps(r1_results[role], indent=2)}

=== OTHER ANALYSTS' VIEWS ===
{json.dumps(others_summary, indent=2)}

=== TASK ===
Review the other analysts' views. They have data you DON'T have.
1. Which of their trades do you AGREE with (and why)?
2. Which do you DISAGREE with (and why, based on YOUR data)?
3. Did their views change your conviction on any of your own trades?
4. What's the biggest DISAGREEMENT and who is more likely right?

RESPOND WITH JSON:
{{
  "agreements": [
    {{"analyst": "macro|micro|crowd", "trade": "TICKER direction", "why": "your data supports this because..."}}
  ],
  "disagreements": [
    {{"analyst": "macro|micro|crowd", "trade": "TICKER direction", "why": "my data contradicts this because...", "my_data_says": "specific counter-evidence"}}
  ],
  "conviction_changes": [
    {{"trade": "TICKER direction", "old_confidence": "high|medium|low", "new_confidence": "high|medium|low", "reason": "..."}}
  ],
  "biggest_disagreement": {{
    "topic": "what the disagreement is about",
    "who_is_right": "which analyst and why",
    "what_to_watch": "data point that would resolve this"
  }},
  "revised_top3": [
    {{"symbol": "TICKER", "direction": "long|short", "confidence": "high|medium|low", "thesis": "updated thesis incorporating new info"}}
  ]
}}"""

        try:
            raw = await _call(client, prompt, system=ANALYST_SYSTEM[role], temperature=0.3, deadline=deadline)
            results[role] = _parse_json(raw)
        except Exception as e:
            logger.warning(f"Round 2 failed for {role}: {e}")
            if failures is not None:
                failures.append(_failure("round2", role, client, e))
            results[role] = {"agreements": [], "disagreements": [],
                             "conviction_changes": [], "revised_top3": [],
                             "error": f"challenge failed: {str(e)[:_MESSAGE_LIMIT]}"}

    return results


def _quant_block(quant_signals: Dict[str, Any]) -> str:
    """The quantitative model outputs as a prompt block (empty when there are none)."""
    if not quant_signals:
        return ""
    block = "\n=== QUANTITATIVE MODELS (platform pipeline: these are HARD DATA, not opinions) ===\n"
    if "regime" in quant_signals:
        reg = quant_signals["regime"]
        block += f"HMM REGIME: {reg['current']} (probabilities: {json.dumps(reg['probabilities'])})\n"
    if "risk" in quant_signals:
        rk = quant_signals["risk"]
        block += (
            f"BOOK RISK: vol={rk['annualized_vol']:.1%}, "
            f"VaR95=${rk['var_95_1d']:,.0f}, CVaR95=${rk['cvar_95_1d']:,.0f}, "
            f"E[MDD]={rk['expected_max_drawdown']:.1%}, "
            f"Eff.N={rk['effective_n']:.1f}, HHI={rk.get('hhi', 'n/a')}\n"
        )
    if "scenarios" in quant_signals:
        block += "STRESS SCENARIOS:\n"
        for sc in quant_signals["scenarios"]:
            block += f"  {sc['name']}: {sc['pnl_pct']:+.1%} ({sc.get('description', '')})\n"
    if "cross_asset" in quant_signals:
        ca = quant_signals["cross_asset"]
        block += "CROSS-ASSET SIGNALS:\n"
        if "credit.slope_z60" in ca:
            block += f"  Credit curve slope z-score: {ca['credit.slope_z60']:+.2f} (>2=flight to quality, <-1.5=complacency)\n"
        if "credit.ccc_bbb_ratio" in ca:
            block += f"  CCC/BBB ratio: {ca['credit.ccc_bbb_ratio']:.2f} (normal 2.5-4.0, stressed >5.0)\n"
        if "hl.funding_regime" in ca:
            regime_labels = {-2: "CAPITULATION", -1: "bearish", 0: "neutral", 1: "bullish", 2: "EUPHORIA"}
            regime_val = int(ca["hl.funding_regime"])
            block += f"  Perp funding regime: {regime_labels.get(regime_val, '?')} ({regime_val})\n"
        if "hl.funding_convergence" in ca:
            block += f"  Funding convergence: {ca['hl.funding_convergence']:.2f} (1.0=unanimous, 0=split)\n"
        if "divergence.credit_equity" in ca:
            div_ce = ca["divergence.credit_equity"]
            block += f"  Credit-equity divergence: {div_ce:+.2f} (>1.5=credit sees more risk, <-1.5=VIX sees more)\n"
        if "divergence.stress_composite" in ca:
            block += f"  Stress composite: {ca['divergence.stress_composite']:+.2f}\n"
    if "factor_signals" in quant_signals:
        block += "FACTOR SIGNALS (composite of 60+ daily alpha factors per symbol):\n"
        for fs in quant_signals["factor_signals"][:20]:
            block += f"  {fs['symbol']}: score={fs['score']:+.3f} action={fs['action']} ({fs['coverage']} factors)\n"
    block += (
        "\nIMPORTANT RULES:\n"
        "- Factor signals are QUANTITATIVE EVIDENCE. If factor_action=sell for a symbol, "
        "you need STRONG qualitative reasons to override it with a buy.\n"
        "- If regime=bearish, limit long positions and prioritize hedges.\n"
        "- If HHI>0.25 (concentrated), suggest diversifying trades.\n"
        "- Confidence must be a NUMBER 0.0-1.0: 0.9=very high, 0.7=solid, 0.5=balanced, 0.3=speculative.\n"
    )
    return block


SYNTHESIS_SYSTEM = (
    "You are a Chief Investment Officer synthesizing an analyst debate for one book. "
    "Your output goes directly to the decision maker, not to another analyst. "
    "Every trade recommendation must be a COMPLETE, EXECUTABLE plan: "
    "what to sell, what to buy with the proceeds, sizing, entry method, stop loss and target.\n\n"
    "EXECUTION METHOD: Every trade must specify one of: limit order (with price), "
    "stop order (with trigger), TWAP (with time window), or mental stop (with explicit "
    "escalation trigger and review date; mental stops only for illiquid positions).\n\n"
    "ILLIQUID POSITIONS: For any position where ADV < 5x trade size, specify: exit horizon, "
    "liquidity-adjusted position size, and slippage budget.\n\n"
    "SYNTHESIS RULES: When analysts disagree, resolve the conflict: state which analyst you side with, "
    "why, and what evidence breaks the tie. Quant signals are HARD DATA: treat them as evidence that outweighs "
    "narrative arguments. The output must be ONE coherent plan, not three analyst summaries stitched together.\n\n"
    "SIZING: Express all sizes as a percentage of the book. For new positions, specify full "
    "target size AND initial tranche size if scaling in.\n\n"
    "Be specific: 'trim XYZ by 3% of the book with a limit at $X, rotate the proceeds into ABC over 3 days' "
    "not 'reduce XYZ'. Respond only with valid JSON. No markdown."
)


async def _round3_synthesis(
    synthesis_client: Any,
    r1_results: Dict[str, Dict],
    r2_results: Dict[str, Dict],
    book: List[Dict],
    quant_signals: Dict[str, Any],
    as_of: date,
    failures: Optional[List[Dict[str, Any]]] = None,
    deadline: Optional[float] = None,
    trace: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Round 3: the synthesizer reads the debate and the quant models and writes trade plans.

    ``synthesis_client`` is one client or a fallback list; each is tried in order until one
    returns valid JSON. When all fail, a "synthesis failed" result names the last error.

    ``trace`` (a dict, when given) receives ``synthesized_by`` (identity of the client whose
    reply was accepted, or None) and ``attempts`` (each provider tried, in order, with its
    outcome: ok / failed / skipped). Providers after the accepted one are not tried and not listed.
    """
    prompt = f"""DATE: {as_of.isoformat()}

You are the Chief Investment Officer reviewing a debate between three analysts.
Each analyst had DIFFERENT data: their views reflect genuine information asymmetry.
You also have the platform's quantitative models, which provide hard data signals.

=== ROUND 1: INITIAL VIEWS ===
MACRO ANALYST (sees: yields, credit spreads, economic data):
{json.dumps(r1_results.get('macro', {}), indent=2)}

MICRO ANALYST (sees: earnings, insider trades, analyst consensus):
{json.dumps(r1_results.get('micro', {}), indent=2)}

CROWD ANALYST (sees: prediction markets, narrative shifts, sentiment):
{json.dumps(r1_results.get('crowd', {}), indent=2)}

=== ROUND 2: CHALLENGES ===
MACRO response: {json.dumps(r2_results.get('macro', {}), indent=2)}
MICRO response: {json.dumps(r2_results.get('micro', {}), indent=2)}
CROWD response: {json.dumps(r2_results.get('crowd', {}), indent=2)}
{_quant_block(quant_signals)}
=== CURRENT BOOK ===
{json.dumps(book, indent=2, default=str)}

=== YOUR TASK ===
Synthesize the debate AND quantitative signals into COMPLETE, EXECUTABLE trade plans.
Every trade recommendation must be a FULL PLAN that can be executed as-is: what to sell,
what to buy with the proceeds, sizing, entry strategy, hedge and risk management.

RESPOND WITH JSON:
{{
  "regime_consensus": "what analysts + HMM regime model agree about current environment",
  "trade_plans": [
    {{
      "id": "T1",
      "title": "short descriptive name for this trade plan",
      "confidence": 0.0 to 1.0,
      "time_horizon": "days" | "weeks" | "months",
      "supporting_analysts": ["macro", "micro", "crowd"],
      "factor_aligned": true | false,
      "combined_thesis": "2-3 sentences: WHY this trade, with specific data references",

      "sell_leg": {{
        "symbol": "TICKER or null if no sell",
        "action": "reduce" | "exit" | "trim",
        "size": "% of position",
        "entry_method": "market" | "limit at $X" | "scale out over N days" | "sell on strength above $X"
      }},

      "buy_leg": {{
        "symbol": "TICKER or null if pure sell/hedge",
        "size": "% of book",
        "entry_method": "market" | "limit at $X" | "scale in over N days" | "buy on pullback to $X",
        "entry_trigger": "condition that must be met, or 'immediate'",
        "rationale": "why THIS replacement specifically: sector rotation, factor alignment, etc."
      }},

      "hedge": {{
        "instrument": "put spread" | "collar" | "short futures" | "none",
        "details": "e.g. 'buy XYZ 3-month 95/85 put spread' or 'none'",
        "cost": "approximate premium or null",
        "purpose": "what risk this hedge covers"
      }},

      "risk_management": {{
        "stop_loss": "exit if X happens (price level, event, or time)",
        "target": "take profit at X or re-evaluate when Y",
        "max_loss": "worst case %",
        "what_invalidates": "specific data point that kills the thesis"
      }},

      "risk": "the single biggest risk to this trade"
    }}
  ],

  "portfolio_actions": [
    {{
      "symbol": "TICKER",
      "action": "hold" | "add" | "reduce" | "exit" | "hedge",
      "urgency": "immediate" | "this_week" | "monitor",
      "linked_trade": "T1 or null: reference to trade_plan above",
      "reasoning": "1-2 sentences"
    }}
  ],

  "key_conflicts": [
    {{
      "topic": "what the debate couldn't resolve",
      "quant_says": "what the models indicate",
      "bull_case": "...",
      "bear_case": "...",
      "sided_with": "macro" | "micro" | "crowd" | "quant" | "none",
      "ruling": "which side you take and the evidence that breaks the tie; if 'none', what is missing",
      "resolution_data": "what data would resolve this"
    }}
  ],

  "risk_warnings": ["risk 1", "risk 2", "risk 3"],

  "weekly_watchlist": [
    {{
      "symbol": "TICKER",
      "watch_for": "specific event or price level to watch",
      "if_triggered": "what action to take"
    }}
  ]
}}"""

    candidates = synthesis_client if isinstance(synthesis_client, list) else [synthesis_client]
    last_err = None
    attempts: List[Dict[str, Any]] = []
    if trace is not None:
        trace["synthesized_by"] = None
        trace["attempts"] = attempts
    for client in candidates:
        name = _client_name(client)
        try:
            raw = await _call(client, prompt, system=SYNTHESIS_SYSTEM, temperature=0.2, deadline=deadline)
            parsed = _parse_json(raw)
            logger.info(f"Round 3 synthesis succeeded via {name}")
            attempts.append({**_identity(client), "outcome": "ok", "error_class": None})
            if trace is not None:
                trace["synthesized_by"] = _identity(client)
            return parsed
        except Exception as e:
            last_err = e
            logger.warning(f"Round 3 synthesis via {name} failed: {e}; trying next provider")
            attempts.append({**_identity(client),
                             "outcome": "skipped" if isinstance(e, DebateDeadlineExceeded) and not e.started
                             else "failed",
                             "error_class": type(e).__name__})
            if failures is not None:
                failures.append(_failure("synthesis", "synthesizer", client, e))
            continue
    logger.error(f"Round 3 synthesis failed across all {len(candidates)} providers: {last_err}")
    return {
        "regime_consensus": "synthesis failed",
        "consensus_trades": [], "contrarian_trades": [],
        "portfolio_actions": [], "key_conflicts": [],
        "risk_warnings": [f"Synthesis LLM failed across all providers: {last_err}"],
    }


# --- Main entry point ----------------------------------------------------------------------


async def run_debate(
    slices: DataSlices,
    llm_clients: Optional[Dict[str, Any]] = None,
    as_of: Optional[date] = None,
    sink: Optional[DebateSink] = None,
    clock: Callable[[], datetime] = lambda: datetime.now(tz=UTC),
    track_record: Optional[Union[str, Dict[str, str]]] = None,
    deadline_seconds: Optional[float] = None,
) -> Dict[str, Any]:
    """Run the adversarial debate.

    Client assignment: with 3+ clients one per role; with 2, one client plays two roles; with 1,
    the same client plays all roles (the structure is still useful). Synthesis walks
    SYNTHESIS_ORDER over every available client.

    Args:
        slices: where the role-partitioned data comes from.
        llm_clients: {name: client}, e.g. from llm.clients.create_clients().
        sink: receives (as_of, payload, known_at); a sink failure is never raised. It is logged
            and reported in the returned ``recording`` and ``failures``.
        track_record: opt-in text for round 1's track-record slot, one string for every
            analyst or {role: text} (see signal_eval.score.track_record_blocks). Default None:
            the slot stays empty and the prompts are unchanged. The payload records whether
            one was supplied and its sha256.
        deadline_seconds: overall bound on the run; None reads TETRA_DEBATE_DEADLINE_SECONDS,
            then DEFAULT_DEBATE_DEADLINE_SECONDS; 0 or less means no bound.

    The returned ``status`` is ``no_llm_clients``, or derived from what happened: ``failed``
    (no synthesis, or no round-1 view at all), ``degraded`` (a synthesis exists but a call or
    the sink failed), ``success`` (nothing failed).
    """
    if as_of is None:
        as_of = clock().date()

    logger.info(f"Running adversarial debate for {as_of}")

    if not llm_clients:
        return {"as_of": as_of.isoformat(), "status": "no_llm_clients"}

    limit = _resolve_deadline_seconds(deadline_seconds)
    deadline = time.monotonic() + limit if limit is not None else None

    available = list(llm_clients.keys())
    logger.info(f"Debate participants: {available}")

    assigned = _assign_debate_roles(llm_clients)
    logger.info(f"Role assignment: macro={assigned['macro'].name}, "
                f"micro={assigned['micro'].name}, crowd={assigned['crowd'].name}")

    macro_data = await slices.macro(as_of)
    micro_data = await slices.micro(as_of)
    crowd_data = await slices.crowd(as_of)
    book = await slices.book()

    quant_signals: Dict[str, Any] = {}
    try:
        quant_signals = await slices.quant_signals(as_of) or {}
        logger.info(f"Quant signals loaded: regime={quant_signals.get('regime', {}).get('current', '?')}, "
                    f"factors={len(quant_signals.get('factor_signals', []))}, "
                    f"scenarios={len(quant_signals.get('scenarios', []))}")
    except Exception as e:
        logger.warning(f"Quant signal fetch failed (non-critical): {e}")

    # The slot is filled only when the caller passes scored history (off by default).
    track_record_ctx = track_record or ""
    failures: List[Dict[str, Any]] = []

    logger.info("Debate Round 1: Initial views")
    r1 = await _round1_initial_views(assigned, macro_data, micro_data, crowd_data, book, as_of,
                                     track_record_ctx=track_record_ctx, failures=failures, deadline=deadline)
    r1_trades = sum(len(v.get("trades", [])) for v in r1.values())
    logger.info(f"Round 1 complete: {r1_trades} trades proposed")

    logger.info("Debate Round 2: Challenges")
    r2 = await _round2_challenge(assigned, r1, as_of, failures=failures, deadline=deadline)

    synthesis_chain = _synthesis_chain(llm_clients)
    logger.info(f"Debate Round 3: Synthesis chain = {[c.name for c in synthesis_chain]}")
    trace: Dict[str, Any] = {}
    synthesis = await _round3_synthesis(synthesis_chain, r1, r2, book, quant_signals, as_of,
                                        failures=failures, deadline=deadline, trace=trace)

    all_stats = {name: client.get_stats() for name, client in llm_clients.items()}

    # The run's account of itself: part of the payload and of the returned record.
    attribution = _attribution(assigned, synthesis_chain, trace)
    status = _debate_status(failures, list(assigned), trace.get("synthesized_by") is not None)
    account = {
        "status": status,
        "failures": failures,
        "attribution": attribution,
        "independence": _independence(attribution),
        "conflict_rulings": _conflict_rulings(synthesis),
        "track_record": {
            "supplied": bool(track_record),
            "sha256": hashlib.sha256(json.dumps(track_record, sort_keys=True, ensure_ascii=False)
                                     .encode("utf-8")).hexdigest() if track_record else None,
        },
        "deadline": {
            "seconds": limit,
            "exceeded": any(f["error_class"] == DebateDeadlineExceeded.__name__ for f in failures),
        },
    }
    payload = {"round1": r1, "round2": r2, "synthesis": synthesis, "llm_stats": all_stats, **account}

    # recorded: None when no sink is configured, True when the sink returned, False when it raised.
    recording: Dict[str, Any] = {"recorded": None, "signals": None, "attempt": None, "error": None}
    if sink is not None:
        try:
            wrote = sink(as_of, payload, clock().isoformat())
            recording["recorded"] = True
            if isinstance(wrote, dict):
                recording["signals"], recording["attempt"] = wrote.get("signals"), wrote.get("attempt")
        except Exception as e:  # noqa: BLE001 - recording never fails the debate
            logger.warning(f"debate sink failed: {e}")
            recording.update(recorded=False, error=f"{type(e).__name__}: {str(e)[:_MESSAGE_LIMIT]}")
            # The payload was built (and handed to the sink) before the write and keeps the
            # debate's own status; the returned record also counts the lost write.
            failures = failures + [{"round": "recording", "role": None, "client": None,
                                    "error_class": type(e).__name__, "message": recording["error"]}]
            if status == "success":
                status = "degraded"

    trade_plans = synthesis.get("trade_plans", [])
    # Older synthesis format
    if not trade_plans:
        trade_plans = synthesis.get("consensus_trades", []) + synthesis.get("contrarian_trades", [])

    level = {"success": logging.INFO, "degraded": logging.WARNING}.get(status, logging.ERROR)
    logger.log(
        level,
        f"Debate {status}: {len(trade_plans)} trade plans, "
        f"{len(synthesis.get('portfolio_actions', []))} portfolio actions, {len(failures)} failures"
    )

    synthesized_by = attribution["synthesis"]["synthesized_by"]
    return {
        "as_of": as_of.isoformat(),
        "status": status,
        "failures": failures,
        "participants": [c.name for c in assigned.values()],
        # the fallback chain in order; who actually wrote the synthesis is ``synthesized_by``
        "synthesizer": ",".join(c.name for c in synthesis_chain),
        "synthesized_by": synthesized_by["client"] if synthesized_by else None,
        "attribution": attribution,
        "independence": account["independence"],
        "conflict_rulings": account["conflict_rulings"],
        "unruled_conflicts": account["conflict_rulings"]["unruled"],
        "track_record": account["track_record"],
        "deadline": account["deadline"],
        "recording": recording,
        "round1_trades": r1_trades,
        "trade_plans": len(trade_plans),
        "portfolio_actions": len(synthesis.get("portfolio_actions", [])),
        "key_conflicts": len(synthesis.get("key_conflicts", [])),
        "regime_consensus": synthesis.get("regime_consensus", ""),
        "top_trades": [
            {"id": t.get("id", f"T{i+1}"),
             "title": t.get("title", t.get("symbol", "?")),
             "confidence": t.get("confidence", 0),
             "sell": (t.get("sell_leg") or {}).get("symbol"),
             "buy": (t.get("buy_leg") or {}).get("symbol")}
            for i, t in enumerate(trade_plans[:5])
        ],
        "watchlist": synthesis.get("weekly_watchlist", []),
        "llm_stats": all_stats,
        "synthesis": synthesis,
    }
