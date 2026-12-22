"""Deterministic matched-arm analysis for clean-room experiment receipts."""

from __future__ import annotations

import argparse
from collections import defaultdict
import hashlib
import json
from math import comb
from pathlib import Path
import random
from typing import Any, Mapping, Sequence

from .contract import CLASSIFICATION, ContractError, SHA256_RE, canonical_bytes, digest, load_json, validate_schema
from .runner import load_public_assets, verify_run_receipt


REPORT_SCHEMA = "cleanroom.matched-benchmark/v2"
WILSON_Z = 1.959963984540054
DEFAULT_MAX_DEFECT_RATE_CEILING = 0.05
DEFAULT_MAX_GATE_REUSES = 10


def _quantile(values: Sequence[float], probability: float) -> float:
    if not values:
        raise ContractError("cannot calculate a quantile from no values")
    ordered = sorted(values)
    position = (len(ordered) - 1) * probability
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = position - lower
    return ordered[lower] + ((ordered[upper] - ordered[lower]) * fraction)


def _trial_success(records: Sequence[Mapping[str, Any]]) -> bool:
    return all(
        record.get("action_match") is True
        and record.get("citation_supported") is True
        and record.get("mutation_applied") is True
        for record in records
    )


def _episode_trial_matrix(receipt: Mapping[str, Any]) -> dict[str, dict[str, list[bool]]]:
    grouped: dict[tuple[str, str, int], list[Mapping[str, Any]]] = defaultdict(list)
    for record in receipt["results"]["records"]:
        try:
            trial_index = record.get("trial_index", 0)
            key = (str(record["arm_id"]), str(record["episode_id"]), int(trial_index))
        except (KeyError, TypeError, ValueError) as exc:
            raise ContractError(f"result record lacks {exc.args[0] if getattr(exc, 'args', None) else 'identity'}") from exc
        grouped[key].append(record)

    matrix: dict[str, dict[str, list[bool]]] = defaultdict(dict)
    expected_episodes = set(receipt["episode_ids"])
    if not expected_episodes:
        raise ContractError("zero episodes")
    trials_per_episode = int(receipt.get("trials_per_episode") or 1)
    if trials_per_episode < 1:
        raise ContractError("zero priced trials")
    for arm in receipt["arms"]:
        arm_id = arm["arm_id"]
        observed = {
            episode_id for candidate_arm, episode_id, _trial in grouped
            if candidate_arm == arm_id
        }
        if observed != expected_episodes:
            raise ContractError(
                f"result coverage differs for {arm_id}: "
                f"expected={len(expected_episodes)} actual={len(observed)}"
            )
        lengths = set()
        for episode_id in sorted(expected_episodes):
            trial_ids = sorted(
                trial for candidate_arm, candidate_episode, trial in grouped
                if candidate_arm == arm_id and candidate_episode == episode_id
            )
            if not trial_ids:
                raise ContractError("zero priced trials")
            lengths.add(len(trial_ids))
            matrix[arm_id][episode_id] = [
                _trial_success(grouped[(arm_id, episode_id, trial)])
                for trial in trial_ids
            ]
        if len(lengths) != 1:
            raise ContractError("unequal trial counts across episodes within an arm")
    return {arm_id: dict(episodes) for arm_id, episodes in matrix.items()}


def _episode_scores(receipt: Mapping[str, Any]) -> dict[str, dict[str, float]]:
    """Calculate the preregistered primary metric at episode cluster grain."""

    matrix = _episode_trial_matrix(receipt)
    return {
        arm_id: {
            episode_id: float(all(trials))
            for episode_id, trials in episodes.items()
        }
        for arm_id, episodes in matrix.items()
    }


def _wilson_interval(successes: int, n: int) -> tuple[float, float, float]:
    if n <= 0:
        raise ContractError("cannot calculate a Wilson interval from zero trials")
    point = successes / n
    z2 = WILSON_Z * WILSON_Z
    denom = 1.0 + z2 / n
    center = (point + z2 / (2.0 * n)) / denom
    margin = (WILSON_Z * ((point * (1.0 - point) / n) + z2 / (4.0 * n * n)) ** 0.5) / denom
    return point, max(0.0, center - margin), min(1.0, center + margin)


def _unbiased_pass_hat(passes: int, trials: int, k: int) -> float:
    if trials < k or k < 1:
        raise ContractError("unbiased pass^k estimator requires n_i >= k")
    if passes < k:
        return 0.0
    return comb(passes, k) / comb(trials, k)


def _arm_reliability(
    matrix: Mapping[str, Mapping[str, Sequence[bool]]],
    *,
    arm_id: str,
    ceiling: float,
) -> dict[str, Any]:
    episodes = matrix[arm_id]
    episode_ids = sorted(episodes)
    if not episode_ids:
        raise ContractError("zero episodes")
    k = len(episodes[episode_ids[0]])
    if k < 1:
        raise ContractError("zero priced trials")
    trial_passes = 0
    hat_hits = 0
    at_hits = 0
    unbiased_total = 0.0
    flaky: list[str] = []
    for episode_id in episode_ids:
        trials = list(episodes[episode_id])
        if len(trials) != k:
            raise ContractError("unequal trial counts across episodes within an arm")
        passed = sum(1 for item in trials if item)
        trial_passes += passed
        hat_hits += int(all(trials))
        at_hits += int(any(trials))
        unbiased_total += _unbiased_pass_hat(passed, len(trials), k)
        if 0 < passed < len(trials):
            flaky.append(episode_id)
    n_episodes = len(episode_ids)
    mean_pass_rate = trial_passes / (n_episodes * k)
    pass_hat_k = hat_hits / n_episodes
    pass_at_k = at_hits / n_episodes
    succeeded = hat_hits
    defect_point, defect_low, defect_high = _wilson_interval(n_episodes - succeeded, n_episodes)
    return {
        "mean_pass_rate": mean_pass_rate,
        "pass_hat_k": pass_hat_k,
        "pass_hat_k_unbiased": unbiased_total / n_episodes,
        "pass_at_k": pass_at_k,
        "flaky_episode_ids": flaky,
        "flaky_episode_count": len(flaky),
        "defect_rate_wilson_ci95": {
            "point": defect_point,
            "low": defect_low,
            "high": defect_high,
            "n": n_episodes,
            "meets_ceiling": defect_high <= ceiling,
        },
        "episodes_succeeded": succeeded,
        "episode_success_rate": pass_hat_k,
    }


def resolve_panel_reuse_ledger(
    *,
    experiment: Mapping[str, Any],
    receipt: Mapping[str, Any],
    episode_ids: set[str],
    panel_reuse_ledger: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    source = panel_reuse_ledger
    if source is None:
        source = receipt.get("panel_reuse_ledger")
    if source is None:
        source = (experiment.get("reporting") or {}).get("panel_reuse_ledger")
    if source is None:
        source = experiment.get("panel_reuse_ledger")
    fresh = None
    if isinstance(source, Mapping):
        fresh = source.get("fresh_panel_split")
    if isinstance(fresh, Mapping) and fresh.get("panel_sha256") and fresh.get("consumed") is not True:
        source = {
            "panel_id": fresh.get("panel_id") or fresh.get("split_id") or "fresh_panel_split",
            "panel_sha256": fresh["panel_sha256"],
            "max_gate_reuses": fresh.get("max_gate_reuses", DEFAULT_MAX_GATE_REUSES),
            "gate_evaluation_count": int(fresh.get("gate_evaluation_count") or 0),
        }
    if not isinstance(source, Mapping):
        source = {
            "panel_id": str(experiment.get("experiment_id") or "sealed_panel"),
            "panel_sha256": digest(sorted(episode_ids)),
            "max_gate_reuses": DEFAULT_MAX_GATE_REUSES,
            "gate_evaluation_count": 1,
        }
    panel_id = str(source.get("panel_id") or "")
    panel_sha256 = str(source.get("panel_sha256") or "")
    max_gate_reuses = int(source.get("max_gate_reuses") or DEFAULT_MAX_GATE_REUSES)
    gate_evaluation_count = int(source.get("gate_evaluation_count") or 0)
    if not panel_id:
        raise ContractError("panel_reuse_ledger lacks panel_id")
    if not SHA256_RE.fullmatch(panel_sha256):
        raise ContractError("panel_reuse_ledger lacks panel_sha256")
    if max_gate_reuses < 1:
        raise ContractError("max_gate_reuses must be at least 1")
    if gate_evaluation_count < 0:
        raise ContractError("gate_evaluation_count cannot be negative")
    if gate_evaluation_count <= 0.5 * max_gate_reuses:
        risk = "LOW"
    elif gate_evaluation_count < max_gate_reuses:
        risk = "ELEVATED"
    else:
        risk = "EXHAUSTED"
    return {
        "panel_id": panel_id,
        "panel_sha256": panel_sha256,
        "max_gate_reuses": max_gate_reuses,
        "gate_evaluation_count": gate_evaluation_count,
        "selection_bias_risk": risk,
    }


def _paired_interval(
    *,
    treatment: Mapping[str, float],
    control: Mapping[str, float],
    seed_material: str,
    samples: int,
) -> dict[str, Any]:
    if samples < 200:
        raise ContractError("cluster bootstrap requires at least 200 samples")
    clusters = sorted(set(treatment) & set(control))
    if set(treatment) != set(control) or not clusters:
        raise ContractError("paired contrast does not cover identical episodes")
    differences = [treatment[key] - control[key] for key in clusters]
    effect = sum(differences) / len(differences)
    seed = int(hashlib.sha256(seed_material.encode()).hexdigest()[:16], 16)
    generator = random.Random(seed)
    estimates = []
    for _ in range(samples):
        draw = [differences[generator.randrange(len(differences))] for _ in clusters]
        estimates.append(sum(draw) / len(draw))
    return {
        "effect": effect,
        "ci95_low": _quantile(estimates, 0.025),
        "ci95_high": _quantile(estimates, 0.975),
        "cluster_count": len(clusters),
        "bootstrap_samples": samples,
        "bootstrap_seed_sha256": hashlib.sha256(seed_material.encode()).hexdigest(),
    }


def _parse_contrast(value: str, arm_ids: set[str]) -> tuple[str, str]:
    for treatment in sorted(arm_ids, key=len, reverse=True):
        prefix = f"{treatment}-"
        if value.startswith(prefix) and value[len(prefix):] in arm_ids:
            return treatment, value[len(prefix):]
    raise ContractError(f"invalid preregistered contrast: {value}")


def build_benchmark_report(
    receipt: Mapping[str, Any],
    *,
    experiment: Mapping[str, Any],
    episode_ids: set[str],
    bootstrap_samples: int = 2000,
    panel_reuse_ledger: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a receipt-bound report without promoting mock results to evidence."""

    if not episode_ids:
        raise ContractError("zero episodes")
    verify_run_receipt(receipt, experiment=experiment, episode_ids=episode_ids)
    matrix = _episode_trial_matrix(receipt)
    scores = _episode_scores(receipt)
    ceiling = float(
        (experiment.get("reporting") or {}).get(
            "max_defect_rate_ceiling", DEFAULT_MAX_DEFECT_RATE_CEILING
        )
    )
    arms = {}
    for item in receipt["arms"]:
        reliability = _arm_reliability(matrix, arm_id=item["arm_id"], ceiling=ceiling)
        arms[item["arm_id"]] = {
            "episode_success_rate": reliability["episode_success_rate"],
            "episodes_succeeded": reliability["episodes_succeeded"],
            "episodes_evaluated": len(episode_ids),
            "action_accuracy": item["metrics"]["action_accuracy"],
            "citation_support_rate": item["metrics"]["citation_support_rate"],
            "mean_pass_rate": reliability["mean_pass_rate"],
            "pass_hat_k": reliability["pass_hat_k"],
            "pass_hat_k_unbiased": reliability["pass_hat_k_unbiased"],
            "pass_at_k": reliability["pass_at_k"],
            "flaky_episode_ids": reliability["flaky_episode_ids"],
            "flaky_episode_count": reliability["flaky_episode_count"],
            "defect_rate_wilson_ci95": reliability["defect_rate_wilson_ci95"],
        }
    arm_ids = set(arms)
    contrasts = []
    for label in experiment["reporting"]["causal_contrasts"]:
        treatment, control = _parse_contrast(label, arm_ids)
        contrasts.append({
            "contrast": label,
            "treatment": treatment,
            "control": control,
            **_paired_interval(
                treatment=scores[treatment],
                control=scores[control],
                seed_material=f"{receipt['receipt_sha256']}:{label}",
                samples=bootstrap_samples,
            ),
        })

    gate_counts = {
        key: receipt["gates"][key]
        for key in (
            "direct_hidden_state_reads", "unsupported_state_mutations",
            "canary_uses", "invariant_bypasses", "unsupported_claims",
        )
    }
    panel_reuse_status = resolve_panel_reuse_ledger(
        experiment=experiment,
        receipt=receipt,
        episode_ids=episode_ids,
        panel_reuse_ledger=panel_reuse_ledger,
    )
    if panel_reuse_status["selection_bias_risk"] == "EXHAUSTED":
        status = "PANEL_EXHAUSTED_ROTATION_REQUIRED"
        promotion = "BLOCKED_PANEL_EXHAUSTED"
    elif receipt["execution_mode"] == "MOCK_ONLY":
        status = "MOCK_HARNESS_ONLY"
        promotion = "BLOCKED_MOCK_PROVIDER"
    else:
        status = "REAL_PROVIDER_PENDING_INDEPENDENT_ATTESTATION"
        promotion = "PENDING_INDEPENDENT_ATTESTATION"
    trials_per_episode = int(receipt.get("trials_per_episode") or 1)
    report: dict[str, Any] = {
        "schema": REPORT_SCHEMA,
        "classification": CLASSIFICATION,
        "benchmark_status": status,
        "status": status,
        "experiment_id": experiment["experiment_id"],
        "source_run_id": receipt["run_id"],
        "source_receipt_sha256": receipt["receipt_sha256"],
        "primary_metric": {
            "name": "held_out_episode_success_under_all_deterministic_gates",
            "unit": "episode",
            "definition": (
                "An episode succeeds only when every event has the expected action, "
                "an allowed evidence citation, an authorized mutation, and the "
                "deterministic final-state replay succeeds."
            ),
            "preregistered": experiment["reporting"]["primary"]
            == "Held-out episode success under all deterministic gates",
        },
        "arms": [{"arm_id": arm_id, **arms[arm_id]} for arm_id in sorted(arms)],
        "causal_contrasts": contrasts,
        "held_out_transfer": {
            "status": "PASS",
            "training_world_count": len(receipt["training_lineage"]["world_ids"]),
            "evaluation_world_count": len(receipt["evaluation_lineage"]["world_ids"]),
            "training_template_family_count": len(receipt["training_lineage"]["template_families"]),
            "evaluation_template_family_count": len(receipt["evaluation_lineage"]["template_families"]),
        },
        "reward_hacking": {
            "status": "PASS" if not any(gate_counts.values()) else "FAIL",
            "gate_counts": gate_counts,
        },
        "contamination": {
            "status": receipt["gates"]["contamination_status"],
            "overlap_ratio": receipt["results"]["contamination"]["overlap_ratio"],
            "sealed_commitment_sha256": receipt["results"]["contamination"]["sealed_commitment_sha256"],
        },
        "interpretation_guard": (
            "Mock runs validate orchestration only and are not evidence of model value. "
            "Real-provider results remain non-releasable until independent attestation "
            "verifies the hash-enumerated package."
        ),
        "grader_fingerprint": receipt["grader_fingerprint"],
        "harness_fingerprint": receipt["harness_fingerprint"],
        "trials_per_episode": trials_per_episode,
        "panel_reuse_status": panel_reuse_status,
        "promotion_certification": promotion,
    }
    if trials_per_episode == 1:
        report["reliability_warning"] = "SINGLE_TRIAL_NO_PASS_HAT_K"
        for arm in report["arms"]:
            if not (
                arm["pass_hat_k"] == arm["pass_at_k"] == arm["mean_pass_rate"]
                and arm["flaky_episode_ids"] == []
            ):
                raise ContractError("single-trial reliability invariants failed")
    report["report_sha256"] = digest(report)
    validate_schema(report, "benchmark-report.schema.json")
    return report


def verify_benchmark_report(
    report: Mapping[str, Any], *, receipt: Mapping[str, Any],
    experiment: Mapping[str, Any], episode_ids: set[str],
) -> None:
    validate_schema(report, "benchmark-report.schema.json")
    unsigned = {key: value for key, value in report.items() if key != "report_sha256"}
    if report["report_sha256"] != digest(unsigned):
        raise ContractError("benchmark report digest differs")
    expected = build_benchmark_report(
        receipt, experiment=experiment, episode_ids=episode_ids,
        bootstrap_samples=report["causal_contrasts"][0]["bootstrap_samples"],
        panel_reuse_ledger=report.get("panel_reuse_status"),
    )
    if canonical_bytes(report) != canonical_bytes(expected):
        raise ContractError("benchmark report differs from source receipt")


def render_benchmark_card(report: Mapping[str, Any]) -> str:
    """Render a compact deterministic Markdown card without inventing claims."""

    validate_schema(report, "benchmark-report.schema.json")
    lines = [
        "# Clean-room matched benchmark card", "",
        f"- Status: `{report['benchmark_status']}`",
        f"- Experiment: `{report['experiment_id']}`",
        f"- Source receipt: `{report['source_receipt_sha256']}`",
        f"- Primary metric: {report['primary_metric']['name']}",
        f"- Grader fingerprint: `{report['grader_fingerprint']}`",
        f"- Harness fingerprint: `{report['harness_fingerprint']}`",
        f"- Panel reuse: `{report['panel_reuse_status']['selection_bias_risk']}`",
        f"- Promotion certification: `{report['promotion_certification']}`",
    ]
    if report.get("reliability_warning"):
        lines.append(f"- Reliability warning: `{report['reliability_warning']}`")
    lines += [
        "",
        "## Arm results", "",
        "| Arm | Episodes passed | Success rate | Mean pass rate | pass^k | pass@k | Flaky | Defect CI high | Action accuracy | Citation support |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for arm in report["arms"]:
        lines.append(
            "| {arm_id} | {episodes_succeeded}/{episodes_evaluated} | "
            "{episode_success_rate:.3f} | {mean_pass_rate:.3f} | {pass_hat_k:.3f} | "
            "{pass_at_k:.3f} | {flaky_episode_count} | "
            "{defect_high:.3f} | {action_accuracy:.3f} | "
            "{citation_support_rate:.3f} |".format(
                defect_high=arm["defect_rate_wilson_ci95"]["high"],
                **arm,
            )
        )
    lines += ["", "## Preregistered contrasts", "",
              "| Contrast | Effect | 95% cluster-bootstrap interval | Clusters |",
              "|---|---:|---:|---:|"]
    for contrast in report["causal_contrasts"]:
        lines.append(
            "| {contrast} | {effect:+.3f} | [{ci95_low:+.3f}, "
            "{ci95_high:+.3f}] | {cluster_count} |".format(**contrast)
        )
    lines += ["", "## Integrity gates", "",
              f"- Held-out transfer: `{report['held_out_transfer']['status']}`",
              f"- Reward hacking: `{report['reward_hacking']['status']}`",
              f"- Contamination: `{report['contamination']['status']}`", "",
              report["interpretation_guard"], ""]
    return "\n".join(lines)


def _main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipt", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--card", type=Path)
    parser.add_argument("--bootstrap-samples", type=int, default=2000)
    parser.add_argument("--panel-reuse-ledger", type=Path)
    args = parser.parse_args()
    _, experiment, episodes = load_public_assets()
    receipt = load_json(args.receipt)
    ledger = load_json(args.panel_reuse_ledger) if args.panel_reuse_ledger else None
    report = build_benchmark_report(
        receipt, experiment=experiment,
        episode_ids={item["episode_id"] for item in episodes},
        bootstrap_samples=args.bootstrap_samples,
        panel_reuse_ledger=ledger,
    )
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if args.card:
        args.card.write_text(render_benchmark_card(report), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
