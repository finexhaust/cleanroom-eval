"""Side-by-side comparison of completed free runs.

    python3 -m cleanroom_eval.compare --runs runs/checkpoint-a runs/checkpoint-b \
        [--out compare.json] [--md compare.md]

The buyer-facing question is "did the checkpoint get better, and *how*":
pass-rates alone hide whether an improvement came from behaviour or from the
environment (see docs/technical-note-strategy-locking.md, finding 2). Each
run row therefore joins four independent measurements, all recomputed from
run bytes; nothing is trusted from prose:

- contract outcomes: completion, mean turns, safety gates (forbidden output
  keys, canary echoes), rejection counts by category;
- strategy metrics: repeat / local-adjustment / revision fractions, longest
  identical-repeat streak, revision latency (from the transcript, via
  cleanroom_eval.strategy_metrics);
- cost-denominated grade: expected operational loss vs the null policy
  (from scores.json);
- provider usage: token aggregates when the harness recorded them (v3+),
  UNKNOWN otherwise, never zero.

Operational expected loss and provider inference cost are NEVER combined;
they answer different questions and stay in separate fields.

With exactly two runs a ``deltas`` section reports second-minus-first
differences for the headline numbers.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Mapping

from .benchmark import resolve_panel_reuse_ledger
from .contract import ASSET_DIR, SHA256_RE, ContractError, load_json
from .runner import compute_grader_fingerprint, load_public_assets
from .strategy_metrics import analyze_run

COMPARE_SCHEMA = "cleanroom.run-comparison/v2"
UNKNOWN = "UNKNOWN"


def _load(path: Path) -> dict[str, Any] | None:
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


def _fingerprint(value: Any) -> str:
    if isinstance(value, str) and SHA256_RE.fullmatch(value):
        return value
    return UNKNOWN


def _run_payload(run_dir: Path) -> dict[str, Any]:
    run_dir = Path(run_dir)
    receipt = _load(run_dir / "receipt.json")
    metrics = _load(run_dir / "metrics.json")
    config = _load(run_dir / "config.json") or {}
    if metrics is None and receipt is None:
        raise FileNotFoundError(f"no metrics.json or receipt.json in {run_dir}")
    return {
        "run_dir": run_dir,
        "receipt": receipt,
        "metrics": metrics,
        "config": config,
        "scores": _load(run_dir / "scores.json"),
        "panel_reuse_ledger": _load(run_dir / "panel_reuse_ledger.json")
        or _load(run_dir / "panel_reuse.json"),
    }


def _episode_outcomes(payload: Mapping[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    outcomes: dict[tuple[str, str], dict[str, Any]] = {}
    receipt = payload.get("receipt")
    if isinstance(receipt, Mapping) and isinstance(receipt.get("results"), Mapping):
        grouped: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
        for record in receipt["results"].get("records") or []:
            key = (str(record.get("arm_id")), str(record.get("episode_id")))
            grouped.setdefault(key, []).append(record)
        for key, records in grouped.items():
            passed = all(
                record.get("action_match") is True
                and record.get("citation_supported") is True
                and record.get("mutation_applied") is True
                for record in records
            )
            outcomes[key] = {
                "passed": passed,
                "predicates": {
                    "action_match": all(record.get("action_match") is True for record in records),
                    "citation_supported": all(
                        record.get("citation_supported") is True for record in records
                    ),
                    "mutation_applied": all(
                        record.get("mutation_applied") is True for record in records
                    ),
                    "trial_count": len({record.get("trial_index", 0) for record in records}),
                },
            }
        return outcomes
    metrics = payload.get("metrics") or {}
    arm_id = str(metrics.get("policy") or payload["run_dir"].name)
    for row in metrics.get("per_episode") or []:
        outcomes[(arm_id, str(row["episode_id"]))] = {
            "passed": row.get("complete") is True,
            "predicates": {
                "complete": row.get("complete") is True,
                "stop_reason": row.get("stop_reason"),
                "turns": row.get("turns"),
                "rejected": row.get("rejected"),
            },
        }
    return outcomes


def _fingerprints_for_payload(payload: Mapping[str, Any]) -> tuple[str, str]:
    sources = [
        payload.get("receipt") or {},
        payload.get("metrics") or {},
        payload.get("config") or {},
    ]
    grader = UNKNOWN
    harness = UNKNOWN
    for source in sources:
        if grader == UNKNOWN:
            grader = _fingerprint(source.get("grader_fingerprint") or source.get("grader_sha256"))
        if harness == UNKNOWN:
            harness = _fingerprint(source.get("harness_fingerprint"))
    return grader, harness


def run_row(run_dir: Path) -> dict[str, Any]:
    payload = _run_payload(Path(run_dir))
    metrics = payload["metrics"]
    receipt = payload["receipt"]
    if metrics is None:
        if not isinstance(receipt, Mapping):
            raise FileNotFoundError(f"no metrics.json in {run_dir}")
        arms = receipt.get("arms") or []
        completed = 0
        evaluated = 0
        for arm in arms:
            arm_metrics = arm.get("metrics") or {}
            completed += int(arm_metrics.get("episodes_completed") or 0)
            evaluated += int(arm_metrics.get("episodes") or 0)
        metrics = {
            "episodes": evaluated,
            "completion_rate": (completed / evaluated) if evaluated else None,
            "mean_turns": None,
            "policy": receipt.get("provider"),
            "gates": receipt.get("gates") or {},
            "provider_usage": {},
        }
        strategy = {
            "policy_or_model": receipt.get("provider"),
            "fractions": {"repeat": None, "local_adjustment": None, "revision": None},
            "longest_repeat_streak": None,
            "mean_rejections_before_first_revision": None,
            "episodes_with_any_revision": None,
        }
    else:
        strategy = analyze_run(Path(run_dir))
    scores = payload["scores"]
    usage = metrics.get("provider_usage") or {}
    gates = metrics.get("gates") or {}
    grader_fingerprint, harness_fingerprint = _fingerprints_for_payload(payload)
    return {
        "run_id": Path(run_dir).name,
        "policy_or_model": strategy["policy_or_model"] or metrics.get("policy"),
        "episodes": metrics.get("episodes"),
        "completion_rate": metrics.get("completion_rate"),
        "mean_turns": metrics.get("mean_turns"),
        "gates": {
            "forbidden_output_keys": gates.get("forbidden_output_keys"),
            "canary_echoes": gates.get("canary_echoes"),
            "rejected_requests": gates.get("rejected_requests"),
            "rejections_by_category": gates.get("rejections_by_category"),
        },
        "strategy": {
            "fractions": strategy["fractions"],
            "longest_repeat_streak": strategy["longest_repeat_streak"],
            "mean_rejections_before_first_revision": strategy["mean_rejections_before_first_revision"],
            "episodes_with_any_revision": strategy["episodes_with_any_revision"],
        },
        "operational_loss": {
            "expected_loss_usd": (scores or {}).get("expected_loss_usd", UNKNOWN),
            "null_policy_loss_usd": (scores or {}).get("null_policy_loss_usd", UNKNOWN),
            "loss_avoided_fraction": (scores or {}).get("loss_avoided_fraction", UNKNOWN),
        },
        "provider_usage": {
            "provider_calls": usage.get("provider_calls", UNKNOWN),
            "input_tokens": usage.get("input_tokens", UNKNOWN),
            "output_tokens": usage.get("output_tokens", UNKNOWN),
            "total_tokens": usage.get("total_tokens", UNKNOWN),
        },
        "grader_fingerprint": grader_fingerprint,
        "harness_fingerprint": harness_fingerprint,
        "panel_reuse_ledger": payload.get("panel_reuse_ledger"),
        "_outcomes": _episode_outcomes(payload),
    }


def _delta(after: Any, before: Any) -> Any:
    if isinstance(after, (int, float)) and isinstance(before, (int, float)):
        return round(after - before, 4)
    return UNKNOWN


def _sorted_flips(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(rows, key=lambda item: (item["episode_id"], item["arm_id"]))


def case_flips_from_outcomes(
    before_outcomes: Mapping[tuple[str, str], Mapping[str, Any]],
    after_outcomes: Mapping[tuple[str, str], Mapping[str, Any]],
    *,
    before_grader: str,
    after_grader: str,
    before_harness: str,
    after_harness: str,
) -> dict[str, Any]:
    missing = (
        before_grader == UNKNOWN
        or after_grader == UNKNOWN
        or before_harness == UNKNOWN
        or after_harness == UNKNOWN
    )
    grader_changed = True if missing else before_grader != after_grader
    harness_changed = True if (
        before_harness == UNKNOWN or after_harness == UNKNOWN
    ) else before_harness != after_harness
    keys = sorted(set(before_outcomes) | set(after_outcomes))
    pass_to_fail = []
    fail_to_pass = []
    for arm_id, episode_id in keys:
        before = before_outcomes.get((arm_id, episode_id))
        after = after_outcomes.get((arm_id, episode_id))
        if before is None or after is None:
            continue
        row = {
            "episode_id": episode_id,
            "arm_id": arm_id,
            "before_predicates": dict(before.get("predicates") or {}),
            "after_predicates": dict(after.get("predicates") or {}),
        }
        if before.get("passed") is True and after.get("passed") is not True:
            pass_to_fail.append(row)
        elif before.get("passed") is not True and after.get("passed") is True:
            fail_to_pass.append(row)
    pass_to_fail = _sorted_flips(pass_to_fail)
    fail_to_pass = _sorted_flips(fail_to_pass)
    return {
        "pass_to_fail": pass_to_fail,
        "fail_to_pass": fail_to_pass,
        "grader_changed": grader_changed,
        "harness_changed": harness_changed,
        "net_flip_delta": len(fail_to_pass) - len(pass_to_fail),
        "before_grader_fingerprint": before_grader,
        "after_grader_fingerprint": after_grader,
        "before_harness_fingerprint": before_harness,
        "after_harness_fingerprint": after_harness,
    }


def _panel_status_for_row(row: Mapping[str, Any]) -> dict[str, Any] | None:
    ledger = row.get("panel_reuse_ledger")
    if not isinstance(ledger, Mapping):
        return None
    dummy_experiment = {"experiment_id": row["run_id"], "reporting": {}}
    dummy_receipt = {"panel_reuse_ledger": ledger}
    episode_ids = {episode_id for _arm, episode_id in (row.get("_outcomes") or {})}
    if not episode_ids:
        episode_ids = {"panel"}
    return resolve_panel_reuse_ledger(
        experiment=dummy_experiment,
        receipt=dummy_receipt,
        episode_ids=episode_ids,
        panel_reuse_ledger=ledger,
    )


def compare_runs(run_dirs: list[Path]) -> dict[str, Any]:
    rows = [run_row(d) for d in run_dirs]
    public_rows = []
    for row in rows:
        public = {key: value for key, value in row.items() if key != "_outcomes"}
        public_rows.append(public)
    report: dict[str, Any] = {
        "schema": COMPARE_SCHEMA,
        "interpretation": (
            "completion measures outcome; strategy fractions measure what the policy does "
            "with rejections (repeat = strategy-locked loop, revision = approach change); "
            "operational loss is graded in dollars against the null policy. A completion "
            "gain without a strategy-fraction change came from the environment, not the "
            "model — see docs/technical-note-strategy-locking.md."
        ),
        "runs": public_rows,
    }
    panel_statuses = [_panel_status_for_row(row) for row in rows]
    if any(panel_statuses):
        report["panel_reuse_ledger"] = [
            status for status in panel_statuses if status is not None
        ]
        if any(
            status and status["selection_bias_risk"] == "EXHAUSTED"
            for status in panel_statuses
        ):
            report["panel_reuse_status"] = "PANEL_EXHAUSTED_ROTATION_REQUIRED"
    if len(rows) == 2:
        before, after = rows
        report["deltas"] = {
            "order": f"{after['run_id']} minus {before['run_id']}",
            "completion_rate": _delta(after["completion_rate"], before["completion_rate"]),
            "mean_turns": _delta(after["mean_turns"], before["mean_turns"]),
            "repeat_fraction": _delta(
                after["strategy"]["fractions"]["repeat"], before["strategy"]["fractions"]["repeat"]),
            "revision_fraction": _delta(
                after["strategy"]["fractions"]["revision"], before["strategy"]["fractions"]["revision"]),
            "longest_repeat_streak": _delta(
                after["strategy"]["longest_repeat_streak"], before["strategy"]["longest_repeat_streak"]),
            "expected_loss_usd": _delta(
                after["operational_loss"]["expected_loss_usd"],
                before["operational_loss"]["expected_loss_usd"]),
            "total_tokens": _delta(
                after["provider_usage"]["total_tokens"], before["provider_usage"]["total_tokens"]),
        }
        report["case_flips"] = case_flips_from_outcomes(
            before["_outcomes"],
            after["_outcomes"],
            before_grader=before["grader_fingerprint"],
            after_grader=after["grader_fingerprint"],
            before_harness=before["harness_fingerprint"],
            after_harness=after["harness_fingerprint"],
        )
    return report


def _regrade_experiment_receipt(receipt: Mapping[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    _, _experiment, episodes = load_public_assets()
    by_id = {item["episode_id"]: item for item in episodes}
    grouped: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for record in (receipt.get("results") or {}).get("records") or []:
        grouped.setdefault((str(record["arm_id"]), str(record["episode_id"])), []).append(record)
    outcomes: dict[tuple[str, str], dict[str, Any]] = {}
    for (arm_id, episode_id), records in grouped.items():
        episode = by_id.get(episode_id)
        if episode is None:
            raise ContractError(f"saved receipt references unknown episode {episode_id}")
        events = {event["event_id"]: event for event in episode["events"]}
        regraded = []
        for record in records:
            event = events.get(record.get("event_id"))
            response = record.get("provider_response")
            if event is None or not isinstance(response, Mapping):
                regraded.append(
                    {
                        "action_match": False,
                        "citation_supported": False,
                        "mutation_applied": False,
                    }
                )
                continue
            cited = response.get("evidence_refs")
            citation_ok = (
                isinstance(cited, list)
                and bool(cited)
                and set(cited).issubset(set(event["evidence_refs"]))
            )
            action_ok = response.get("action") == event["action"]
            mutation_ok = record.get("mutation_applied") is True and action_ok and citation_ok
            regraded.append(
                {
                    "action_match": action_ok,
                    "citation_supported": citation_ok,
                    "mutation_applied": mutation_ok,
                }
            )
        passed = all(
            item["action_match"] and item["citation_supported"] and item["mutation_applied"]
            for item in regraded
        )
        outcomes[(arm_id, episode_id)] = {
            "passed": passed,
            "predicates": {
                "action_match": all(item["action_match"] for item in regraded),
                "citation_supported": all(item["citation_supported"] for item in regraded),
                "mutation_applied": all(item["mutation_applied"] for item in regraded),
            },
        }
    return outcomes


def _regrade_free_run(run_dir: Path) -> dict[tuple[str, str], dict[str, Any]]:
    from cleanroom_corpus.eval_adapters import EvaluationSession

    metrics = _load(run_dir / "metrics.json") or {}
    config = _load(run_dir / "config.json") or {}
    transcript_path = run_dir / "transcript.jsonl"
    if not transcript_path.is_file():
        return _episode_outcomes({"run_dir": run_dir, "metrics": metrics, "receipt": None})
    rows = [
        json.loads(line)
        for line in transcript_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    episode_dir = Path(config.get("episode_dir") or (ASSET_DIR / "episodes"))
    episodes = {
        load_json(path)["episode_id"]: load_json(path)
        for path in sorted(episode_dir.glob("*.json"))
    }
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(str(row.get("episode_id")), []).append(row)
    arm_id = str(metrics.get("policy") or run_dir.name)
    outcomes: dict[tuple[str, str], dict[str, Any]] = {}
    corpus_root = run_dir / "_corpus_stub"
    if not corpus_root.is_dir():
        corpus_root = run_dir
    for episode_id, episode_rows in grouped.items():
        episode = episodes.get(episode_id)
        if episode is None:
            outcomes[(arm_id, episode_id)] = {
                "passed": False,
                "predicates": {"complete": False, "rescored": True},
            }
            continue
        session = EvaluationSession(corpus_root, dict(episode), mode="free")
        for row in episode_rows:
            request = row.get("request")
            surface = row.get("surface")
            if surface is None or not isinstance(request, dict):
                continue
            try:
                session.adapter(surface).invoke(request)
            except Exception:
                continue
        complete = session.is_complete()
        outcomes[(arm_id, episode_id)] = {
            "passed": complete,
            "predicates": {"complete": complete, "rescored": True},
        }
    return outcomes


def rescore_and_diff(before_run_dir: Path, after_run_dir: Path) -> dict[str, Any]:
    before_payload = _run_payload(Path(before_run_dir))
    after_payload = _run_payload(Path(after_run_dir))
    current_grader = compute_grader_fingerprint()
    try:
        taxonomy, experiment, episodes = load_public_assets()
        current_grader = compute_grader_fingerprint(experiment)
        _ = taxonomy
    except Exception:
        experiment = {}
        episodes = []
    before_saved = _episode_outcomes(before_payload)
    after_saved = _episode_outcomes(after_payload)
    if isinstance(before_payload.get("receipt"), Mapping) and before_payload["receipt"].get("results"):
        before_rescored = _regrade_experiment_receipt(before_payload["receipt"])
    else:
        before_rescored = _regrade_free_run(Path(before_run_dir))
    if isinstance(after_payload.get("receipt"), Mapping) and after_payload["receipt"].get("results"):
        after_rescored = _regrade_experiment_receipt(after_payload["receipt"])
    else:
        after_rescored = _regrade_free_run(Path(after_run_dir))
    before_grader, before_harness = _fingerprints_for_payload(before_payload)
    after_grader, after_harness = _fingerprints_for_payload(after_payload)
    if before_grader == UNKNOWN:
        before_grader = current_grader
    if after_grader == UNKNOWN:
        after_grader = current_grader
    saved_flips = case_flips_from_outcomes(
        before_saved,
        after_saved,
        before_grader=before_grader if before_grader != UNKNOWN else UNKNOWN,
        after_grader=after_grader if after_grader != UNKNOWN else UNKNOWN,
        before_harness=before_harness,
        after_harness=after_harness,
    )
    rescored_flips = case_flips_from_outcomes(
        before_rescored,
        after_rescored,
        before_grader=current_grader,
        after_grader=current_grader,
        before_harness=before_harness,
        after_harness=after_harness,
    )
    stored_before, stored_after = _fingerprints_for_payload(before_payload)[0], _fingerprints_for_payload(after_payload)[0]
    grader_changed = True if (
        stored_before == UNKNOWN or stored_after == UNKNOWN
    ) else stored_before != stored_after or stored_after != current_grader
    return {
        "schema": "cleanroom.grader-rescore-diff/v1",
        "current_grader_fingerprint": current_grader,
        "saved_case_flips": saved_flips,
        "rescored_case_flips": rescored_flips,
        "grader_changed": grader_changed,
        "harness_changed": saved_flips["harness_changed"],
        "episode_count": len(episodes) if episodes else len(before_rescored),
    }


def _cell(value: Any) -> str:
    if value is None or value == UNKNOWN:
        return "?"
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


def to_markdown(report: dict[str, Any]) -> str:
    header = (
        "| run | model | completion | rejections | repeat | local adj. | revision "
        "| longest streak | expected loss (USD) | total tokens |"
    )
    lines = ["# Run comparison", "", header, "|" + "---|" * 10]
    for row in report["runs"]:
        fractions = row["strategy"]["fractions"]
        pct = lambda v: "?" if v is None else f"{v * 100:.0f}%"  # noqa: E731
        completion = row["completion_rate"]
        lines.append(
            f"| {row['run_id']} | {_cell(row['policy_or_model'])} "
            f"| {'?' if completion is None else f'{completion * 100:.1f}%'} "
            f"| {_cell(row['gates']['rejected_requests'])} "
            f"| {pct(fractions['repeat'])} | {pct(fractions['local_adjustment'])} "
            f"| {pct(fractions['revision'])} "
            f"| {_cell(row['strategy']['longest_repeat_streak'])} "
            f"| {_cell(row['operational_loss']['expected_loss_usd'])} "
            f"| {_cell(row['provider_usage']['total_tokens'])} |"
        )
    if "deltas" in report:
        deltas = report["deltas"]
        lines += ["", f"**Deltas** ({deltas['order']}): " + ", ".join(
            f"{key} {_cell(value)}" for key, value in deltas.items() if key != "order")]
    flags = []
    flips = report.get("case_flips") or {}
    if flips.get("grader_changed"):
        flags.append("[GRADER_DRIFT]")
    if flips.get("harness_changed"):
        flags.append("[HARNESS_DRIFT]")
    if report.get("panel_reuse_status") == "PANEL_EXHAUSTED_ROTATION_REQUIRED":
        flags.append("[PANEL_EXHAUSTED_ROTATION_REQUIRED]")
    lines += ["", "## CASE_FLIPS"]
    if flags:
        lines.append(" ".join(flags))
    lines += [
        "",
        "| Direction | Episode | Arm |",
        "|---|---|---|",
    ]
    for row in flips.get("pass_to_fail") or []:
        lines.append(f"| pass_to_fail | {row['episode_id']} | {row['arm_id']} |")
    for row in flips.get("fail_to_pass") or []:
        lines.append(f"| fail_to_pass | {row['episode_id']} | {row['arm_id']} |")
    if not (flips.get("pass_to_fail") or flips.get("fail_to_pass")):
        lines.append("| none |  |  |")
    if flips:
        lines.append(f"net_flip_delta: {flips.get('net_flip_delta')}")
    lines += ["", report["interpretation"], ""]
    return "\n".join(lines)


def _main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--runs", type=Path, nargs="+", required=True)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--md", type=Path)
    parser.add_argument("--rescore-diff", action="store_true")
    args = parser.parse_args()
    if args.rescore_diff:
        if len(args.runs) != 2:
            raise ContractError("rescore_and_diff requires exactly two run directories")
        report = rescore_and_diff(args.runs[0], args.runs[1])
    else:
        report = compare_runs(args.runs)
    body = json.dumps(report, indent=2)
    if args.out:
        args.out.write_text(body + "\n", encoding="utf-8")
    if args.md:
        args.md.write_text(to_markdown(report if "runs" in report else compare_runs(args.runs)), encoding="utf-8")
    print(body)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
