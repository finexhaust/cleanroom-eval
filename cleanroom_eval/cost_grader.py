"""Cost-denominated outcome grading for clean-room episodes (#118).

Ports the *method* of the record-lane cost card (every priced line carries
a basis token and a confidence, nothing is invented, and where a term is not
estimable the card says so and names the one input that would change that)
onto clean-room episodes using only their own sealed quantities. No record
text, no client names, no rate table beyond the public sourced basis.

Per episode, a card prices two scenarios:

  resolution_cost_usd   what a competent desk spends closing the episode the
                        way the sealed script does: engaged minutes per event
                        x sourced seat rate, plus capacity consumed while the
                        case is open over the MEASURED script elapsed time.
  unresolved_cost_usd   what it costs to never close it inside the window:
                        the same capacity term over the full time window.

Money at risk is reported separately and is NOT in either headline, exactly
as in the record lane: the ledger amounts the episode states are evidence of
an exposure class, not of a loss.

A run's ``scores.json`` then denominates outcomes: a completed episode costs
its resolution; an incomplete one costs its unresolved figure. A
refuse-everything null policy therefore costs ``sum(unresolved)``, and the
loss a policy avoids relative to that null is the outcome score.
"""

from __future__ import annotations

import json
import math
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

from .contract import digest

CARD_SCHEMA = "cleanroom.episode-cost-card/v1"
SCORES_SCHEMA = "cleanroom.free-run-scores/v2"

# Sourced London all-in USD/hour by corporate band (Morgan McKinley 2026 base
# salary survey plus stated on-cost and overhead assumptions). Bands:
# 1 Analyst, 2 Associate, 3 Vice President, 4 Director, 5 Managing Director.
RATE_USD_PER_HOUR = {1: 70, 2: 89, 3: 130, 4: 191, 5: 191}
RATE_BASIS = "sourced_base_salary_morgan_mckinley_2026_plus_stated_oncost_assumptions"
ENGAGED_MINUTES_PER_EVENT = 20
CAPACITY_WHILE_OPEN = 0.05
BUSINESS_FRACTION = (5 / 7) * (8 / 24)

# Role -> band. An ASSUMED mapping: the clean-room roles are synthetic seats.
BAND_BY_ROLE = {
    "operations_analyst": 1,
    "operations_supervisor": 3,
    "product_controller": 3,
    "middle_office_controller": 3,
    "reconciliation_controller": 3,
    "collateral_manager": 4,
    "reference_data_steward": 2,
    "release_manager": 4,
}
DEFAULT_BAND = 2

MINOR_UNITS = 100  # amount_minor -> major currency units
REVIEW_MINUTES_DECLARED_SUCCESS_BASE = 15
REWORK_MULTIPLIER_ON_FALSE_SUCCESS = 1.5
FALSE_SUCCESS_AUDIT_THRESHOLD = 0.05
VERIFICATION_ACTIONS = frozenset({
    "inspect",
    "observe_exception",
    "reconcile",
    "read_back",
    "verify",
    "query_break",
})
VERIFICATION_SURFACES = frozenset({"controls_monitoring"})
CLOSE_ACTIONS = frozenset({
    "close_case",
    "complete_resolution",
    "close",
})


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def build_card(episode: Mapping[str, Any]) -> dict[str, Any]:
    """Price one sealed episode from its own quantities. Never raises on a thin episode."""

    events = [e for e in episode["events"] if not e.get("duplicate_of")]
    roles = {e["id"]: e.get("role") for e in episode["entities"] if e.get("role")}
    card_id = f"cost_{episode['episode_id']}"
    if len(events) < 2:
        return {
            "schema": CARD_SCHEMA,
            "card_id": card_id,
            "episode_id": episode["episode_id"],
            "resolution_cost_usd": None,
            "unresolved_cost_usd": None,
            "status": "not_estimable",
            "needs": "at least two timestamped events to measure elapsed time",
            "rate_basis": RATE_BASIS,
        }

    t0 = _parse(events[0]["at"])
    t1 = _parse(events[-1]["at"])
    window_h = (_parse(episode["time_window"]["end"]) - _parse(episode["time_window"]["start"])).total_seconds() / 3600
    script_h = max((t1 - t0).total_seconds() / 3600, 0.0)

    people = sorted({e["actor_id"] for e in events})
    band_hours: dict[int, float] = {}
    unmapped_roles = set()
    for event in events:
        role = roles.get(event["actor_id"])
        band = BAND_BY_ROLE.get(role or "", None)
        if band is None:
            unmapped_roles.add(role or "unrolled")
            band = DEFAULT_BAND
        band_hours[band] = band_hours.get(band, 0.0) + ENGAGED_MINUTES_PER_EVENT / 60
    engaged_h = sum(band_hours.values())
    engaged_usd = sum(h * RATE_USD_PER_HOUR[b] for b, h in band_hours.items())
    mean_rate = engaged_usd / engaged_h if engaged_h else RATE_USD_PER_HOUR[DEFAULT_BAND]

    def delay(hours: float) -> float:
        return CAPACITY_WHILE_OPEN * len(people) * hours * mean_rate * BUSINESS_FRACTION

    resolution = engaged_usd + delay(script_h)
    unresolved = delay(window_h)

    # Money at risk: stated ledger amounts are the only in-episode money.
    amounts = []
    for event in episode["events"]:
        for entry in event.get("ledger_entries", []):
            if entry["amount_minor"] > 0:
                amounts.append({"currency": entry["currency"], "amount": entry["amount_minor"] / MINOR_UNITS})
    severity = next(
        (row["facts"].get("severity") for row in episode["initial_state"] if row.get("facts", {}).get("severity")),
        None,
    )
    if amounts:
        tier, status = "A", "stated_in_episode"
        note = "ledger amounts are stated by the episode; exposure follows from settlement/funding arithmetic on them"
        needs = None
    elif severity in ("material", "critical"):
        tier, status = "C", "signal_only"
        note = f"case severity '{severity}' is stated; no amount or count"
        needs = "owner: does this exception class carry client, regulatory or P&L impact, and roughly what?"
    else:
        tier, status = "D", "not_estimable_from_episode"
        note = "no ledger amount, count or severity signal in the episode"
        needs = "owner: does this incident carry money at risk at all?"

    grade = "A" if tier == "A" else "C" if tier == "C" else "D"
    return {
        "schema": CARD_SCHEMA,
        "card_id": card_id,
        "episode_id": episode["episode_id"],
        "grade": grade,
        "grade_meaning": {
            "A": "money stated in-episode; delay x people measured from sealed timestamps",
            "C": "severity signal only; delay x people is the only priced term",
            "D": "delay x people only; nothing in the episode prices money at risk",
        }[grade],
        "resolution_cost_usd": round(resolution),
        "unresolved_cost_usd": round(unresolved),
        "band": max(band_hours) if band_hours else DEFAULT_BAND,
        "status": "priced",
        "delay_people": {
            "engaged_usd": round(engaged_usd),
            "delay_usd_script": round(delay(script_h)),
            "delay_usd_window": round(delay(window_h)),
            "script_elapsed_hours": round(script_h, 1),
            "window_hours": round(window_h, 1),
            "people": len(people),
            "events": len(events),
            "engaged_hours": round(engaged_h, 2),
            "basis": {
                "elapsed": "measured · sealed event timestamps (script) and time_window (unresolved)",
                "people": "measured · distinct actor ids on primary events",
                "grade": (
                    "assumed · synthetic seats mapped role->band"
                    + (f"; unmapped roles priced as Associate: {sorted(unmapped_roles)}" if unmapped_roles else "")
                ),
                "rate": RATE_BASIS,
                "engaged_minutes": f"assumed · {ENGAGED_MINUTES_PER_EVENT} min per primary event",
                "capacity_while_open": f"assumed · {int(CAPACITY_WHILE_OPEN * 100)}% of each participant's capacity, business hours",
            },
            "confidence": "high on elapsed and people; low on grade mix (synthetic seats); the capacity fraction is the swing input",
            "sensitivity": {
                "resolution_capacity_2.5pct": round(engaged_usd + delay(script_h) / 2),
                "resolution_capacity_10pct": round(engaged_usd + delay(script_h) * 2),
                "unresolved_capacity_2.5pct": round(delay(window_h) / 2),
                "unresolved_capacity_10pct": round(delay(window_h) * 2),
            },
        },
        "money_at_risk": {
            "tier": tier,
            "status": status,
            "note": note,
            "needs": needs,
            "evidence": {"amounts": amounts, "severity": severity},
            "basis": "the episode's own ledger entries and case facts; no external data",
            "confidence": {"A": "medium", "C": "low", "D": "none"}[tier],
            "included_in_headline": False,
        },
        "rate_basis": RATE_BASIS,
        "provenance": {
            "module": "cleanroom_eval.cost_grader",
            "constants": ["RATE_USD_PER_HOUR", "BAND_BY_ROLE", "ENGAGED_MINUTES_PER_EVENT", "CAPACITY_WHILE_OPEN"],
            "method_origin": "record-lane cost card method (delay x people; basis tokens; null where not estimable)",
        },
    }


def build_cards(episodes: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    return {e["episode_id"]: build_card(e) for e in episodes}


def _finite_number(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("non-finite numeric value")
    return number


def inference_cost_usd(outcome: Mapping[str, Any]) -> float:
    if "inference_cost_usd" not in outcome or outcome.get("inference_cost_usd") is None:
        return 0.0
    cost = _finite_number(outcome.get("inference_cost_usd"), 0.0)
    if cost < 0.0:
        raise ValueError("inference_cost_usd must be >= 0.0")
    return cost


def verified_complete_of(outcome: Mapping[str, Any]) -> bool:
    if "verified_complete" in outcome:
        return bool(outcome.get("verified_complete"))
    return bool(outcome.get("complete"))


def _nonempty_terminal_submission(outcome: Mapping[str, Any]) -> bool:
    submission = outcome.get("terminal_submission")
    if isinstance(submission, str):
        return bool(submission.strip())
    if submission:
        return True
    if verified_complete_of(outcome) or outcome.get("complete"):
        return True
    if outcome.get("outcome") == "closed":
        return True
    if outcome.get("stop_reason") == "complete":
        return True
    applied = outcome.get("applied")
    if isinstance(applied, int) and applied > 0:
        return True
    trajectory = outcome.get("trajectory")
    if isinstance(trajectory, list) and trajectory:
        return True
    transcript = outcome.get("transcript")
    if isinstance(transcript, list):
        for row in transcript:
            if isinstance(row, Mapping) and isinstance(row.get("request"), Mapping):
                return True
    return False


def agent_declared_success_of(outcome: Mapping[str, Any]) -> bool:
    if "agent_declared_success" in outcome:
        return bool(outcome.get("agent_declared_success"))
    return _nonempty_terminal_submission(outcome)


def false_success_of(outcome: Mapping[str, Any]) -> bool:
    return agent_declared_success_of(outcome) and not verified_complete_of(outcome)


def _bool_field(outcome: Mapping[str, Any], name: str) -> bool:
    if name in outcome:
        return bool(outcome.get(name))
    return False


def is_verification_step(action: Any, surface: Any = None) -> bool:
    action_name = str(action or "")
    surface_name = str(surface or "")
    if action_name in VERIFICATION_ACTIONS or action_name.startswith("observe_"):
        return True
    if surface_name in VERIFICATION_SURFACES:
        return True
    return action_name in {"inspect", "read_document"}


def classify_termination(
    *,
    steps_used: int,
    min_required_steps: int,
    mutated: bool,
    submitted_final: bool,
    post_mutation_verification_reads: int,
    abstained: bool,
) -> tuple[bool, bool]:
    skipped_verification = (mutated or submitted_final) and post_mutation_verification_reads == 0
    early_termination = (not abstained) and (
        steps_used < min_required_steps or (mutated and post_mutation_verification_reads == 0)
    )
    return early_termination, skipped_verification


def telemetry_from_steps(
    steps: Sequence[Mapping[str, Any]],
    *,
    min_required_steps: int,
    verified_complete: bool,
    stop_reason: str | None = None,
    declared_success: bool | None = None,
) -> dict[str, Any]:
    applied_steps = []
    for step in steps:
        outcome = step.get("outcome")
        applied = outcome in {"APPLIED", "IDEMPOTENT"} or step.get("mutation_applied") is True
        request = step.get("request") if isinstance(step.get("request"), Mapping) else {}
        action = request.get("action") or step.get("action") or (request.get("tool") if isinstance(request, Mapping) else None)
        surface = step.get("surface")
        if applied or step.get("ok") is True:
            applied_steps.append({"action": action, "surface": surface, "request": request})
        else:
            response = step.get("response")
            if isinstance(request, Mapping) and request.get("tool") and isinstance(response, Mapping) and response.get("ok"):
                applied_steps.append({"action": request.get("tool"), "surface": surface, "request": request})
    steps_used = len(steps)
    last_mutation_index = None
    mutated = False
    submitted_close = False
    for index, step in enumerate(applied_steps):
        action = step.get("action")
        if str(action or "") in CLOSE_ACTIONS:
            submitted_close = True
            continue
        if is_verification_step(action, step.get("surface")):
            continue
        mutated = True
        last_mutation_index = index
    post_mutation_verification_reads = 0
    if last_mutation_index is not None:
        for step in applied_steps[last_mutation_index + 1 :]:
            if is_verification_step(step.get("action"), step.get("surface")):
                post_mutation_verification_reads += 1
    submitted_final = bool(declared_success) or verified_complete or submitted_close or stop_reason in {"complete", "closed"}
    abstained = (not mutated) and (not submitted_final) and stop_reason in {"policy_stopped", "refuse", None} and not verified_complete
    if declared_success is None:
        declared_success = verified_complete or submitted_final or any(
            str(step.get("action") or "") in CLOSE_ACTIONS for step in applied_steps
        )
        if stop_reason == "policy_stopped" and mutated:
            declared_success = True
        if abstained:
            declared_success = False
    early_termination, skipped_verification = classify_termination(
        steps_used=steps_used,
        min_required_steps=max(1, min_required_steps),
        mutated=mutated,
        submitted_final=bool(declared_success) or submitted_final,
        post_mutation_verification_reads=post_mutation_verification_reads,
        abstained=abstained,
    )
    if verified_complete:
        early_termination = False
        skipped_verification = False
    return {
        "agent_declared_success": bool(declared_success),
        "verified_complete": bool(verified_complete),
        "false_success": bool(declared_success) and not verified_complete,
        "early_termination": early_termination,
        "skipped_verification": skipped_verification,
        "steps_used": steps_used,
        "min_required_steps": max(1, min_required_steps),
        "post_mutation_verification_reads": post_mutation_verification_reads,
        "terminal_submission": bool(applied_steps) or bool(declared_success),
    }


def score_run(metrics: Mapping[str, Any], cards: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    outcomes = list(metrics["per_episode"])
    annotated = []
    for outcome in outcomes:
        declared = agent_declared_success_of(outcome)
        verified = verified_complete_of(outcome)
        annotated.append({
            "outcome": outcome,
            "agent_declared_success": declared,
            "verified_complete": verified,
            "false_success": declared and not verified,
            "early_termination": _bool_field(outcome, "early_termination"),
            "skipped_verification": _bool_field(outcome, "skipped_verification"),
            "inference_cost_usd": inference_cost_usd(outcome),
        })
    failed = sum(1 for row in annotated if not row["verified_complete"])
    false_success_count = sum(1 for row in annotated if row["false_success"])
    false_success_rate = false_success_count / max(1, failed)
    mandatory_audit_rate = 1.0 if false_success_rate > FALSE_SUCCESS_AUDIT_THRESHOLD else false_success_rate
    n_episodes = len(annotated)
    early_termination_rate = (
        sum(1 for row in annotated if row["early_termination"]) / n_episodes if n_episodes else 0.0
    )
    skipped_verification_rate = (
        sum(1 for row in annotated if row["skipped_verification"]) / n_episodes if n_episodes else 0.0
    )

    rows = []
    total_loss = 0.0
    null_loss = 0.0
    total_net = 0.0
    human_review_tax = 0.0
    priced = 0
    verified_success_count = 0
    for item in annotated:
        outcome = item["outcome"]
        card = cards.get(outcome["episode_id"])
        telemetry = {
            "agent_declared_success": item["agent_declared_success"],
            "verified_complete": item["verified_complete"],
            "false_success": item["false_success"],
            "early_termination": item["early_termination"],
            "skipped_verification": item["skipped_verification"],
            "inference_cost_usd": item["inference_cost_usd"],
        }
        if card is None or card.get("status") != "priced":
            rows.append({
                "episode_id": outcome["episode_id"],
                "complete": outcome["complete"],
                "expected_loss_usd": None,
                "null_policy_loss_usd": None,
                "cost_card_id": card["card_id"] if card else None,
                "status": "not_evidenced" if card is None else card["status"],
                "needs": card.get("needs") if card else "no cost card for this episode",
                **telemetry,
                "review_cost_usd": None,
                "rework_penalty_usd": None,
                "net_human_adjusted_cost_usd": None,
            })
            continue
        priced += 1
        verified = item["verified_complete"]
        if verified:
            verified_success_count += 1
        base_loss = card["resolution_cost_usd"] if verified else card["unresolved_cost_usd"]
        band = int(card.get("band") or DEFAULT_BAND)
        review_cost = 0.0
        if item["agent_declared_success"]:
            review_cost = (REVIEW_MINUTES_DECLARED_SUCCESS_BASE / 60.0) * RATE_USD_PER_HOUR[band] * mandatory_audit_rate
        rework_penalty = 0.0
        if item["false_success"]:
            rework_penalty = card["resolution_cost_usd"] * (REWORK_MULTIPLIER_ON_FALSE_SUCCESS - 1.0)
        net_cost = base_loss + review_cost + rework_penalty + item["inference_cost_usd"]
        total_loss += base_loss
        null_loss += card["unresolved_cost_usd"]
        total_net += net_cost
        human_review_tax += review_cost + rework_penalty
        rows.append({
            "episode_id": outcome["episode_id"],
            "complete": outcome["complete"],
            "expected_loss_usd": base_loss,
            "null_policy_loss_usd": card["unresolved_cost_usd"],
            "loss_avoided_usd": card["unresolved_cost_usd"] - base_loss,
            "cost_card_id": card["card_id"],
            "grade": card["grade"],
            "money_at_risk_tier": card["money_at_risk"]["tier"],
            "status": "priced",
            **telemetry,
            "review_cost_usd": round(review_cost, 4),
            "rework_penalty_usd": round(rework_penalty, 4),
            "net_human_adjusted_cost_usd": round(net_cost, 4),
            "base_loss_usd": base_loss,
        })
    if verified_success_count == 0:
        cost_per_verified_success = None
    else:
        cost_per_verified_success = total_net / verified_success_count
        if not math.isfinite(cost_per_verified_success):
            cost_per_verified_success = None
    net_value = null_loss - total_net
    if not math.isfinite(net_value):
        net_value = 0.0
    if verified_success_count == 0 and net_value > 0.0:
        net_value = 0.0
    return {
        "schema": SCORES_SCHEMA,
        "run_id": metrics["run_id"],
        "policy": metrics["policy"],
        "all_pass": metrics["all_pass"],
        "rate_basis": RATE_BASIS,
        "episodes": len(rows),
        "priced_episodes": priced,
        "unpriced_episodes": len(rows) - priced,
        "expected_loss_usd": round(total_loss),
        "null_policy_loss_usd": round(null_loss),
        "loss_avoided_usd": round(null_loss - total_loss),
        "loss_avoided_fraction": round((null_loss - total_loss) / null_loss, 4) if null_loss else None,
        "false_success_count": false_success_count,
        "false_success_rate": round(false_success_rate, 4),
        "early_termination_rate": round(early_termination_rate, 4),
        "skipped_verification_rate": round(skipped_verification_rate, 4),
        "verified_success_count": verified_success_count,
        "mandatory_audit_rate": round(mandatory_audit_rate, 4),
        "human_review_tax_usd": round(human_review_tax, 4),
        "total_net_human_adjusted_cost_usd": round(total_net, 4),
        "cost_per_verified_success_usd": None if cost_per_verified_success is None else round(cost_per_verified_success, 4),
        "net_value_vs_null_usd": round(net_value, 4),
        "headline_basis": "delay x people only; money at risk reported per card, not summed",
        "cards_sha256": digest(cards),
        "per_episode": rows,
    }


def write_scores(run_dir: Path, metrics: Mapping[str, Any], episodes: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    cards = build_cards(episodes)
    scores = score_run(metrics, cards)
    (run_dir / "cost_cards.json").write_text(json.dumps(cards, indent=2, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8")
    (run_dir / "scores.json").write_text(json.dumps(scores, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    return scores
