"""Offline CE-SEAL issuer. Run only in the authorised store, on reviewed code."""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
from pathlib import Path
import tempfile

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .. import ce_seal as seal, free_run
from ..contract import ASSET_DIR, canonical_bytes, digest, file_sha256, load_json


def require(ok: bool) -> None:
    if not ok:
        raise ValueError("unresolved evidence")


class Recorded:
    """Consume only the recorded requests. Never call a provider or trust its verdict."""

    def __init__(self, rows):
        self.rows = rows
        self.versions = []

    def propose(self, card, observation, turn):
        self.versions.append({x["object_id"]: x["version"] for x in observation["visible_state"]})
        row = self.rows[turn - 1]
        return {"surface": row["surface"], "request": row["request"]}


def play(pair, rows, root, budget):
    fresh = []
    require(0 < len(rows) <= budget and [r["turn"] for r in rows] == list(range(1, len(rows) + 1)))
    policy = Recorded(rows)
    outcome = free_run.run_episode(*pair, policy, corpus_root=root,
                                   turn_limit=len(rows), transcript=fresh, run_salt="offline")
    require(len(rows) == len(fresh) and outcome.state_changes_outside_contract == 0)
    return outcome, fresh, policy.versions


def completion(outcome):
    return None if outcome.complete else 101


def disposition(recorded, actual):
    return 102 if recorded != actual else None


def transport(status, retries, limit, decision):
    if status == 429 and retries < limit and (decision is None or decision <= 0):
        return 103
    return None


def replay(pair, rows, metric, reference, root, config, telemetry):
    """One terminal failure per episode. Give the earliest verifier error precedence."""
    budget = config["turn_limit"]
    if metric["stop_reason"] == "policy_error":
        require(len(rows) == len(telemetry) == 1 and rows[0]["outcome"] == "POLICY_ERROR")
        status = telemetry[0]["status"]
        require(status == 429 and "429" in rows[0]["error"])
        limit = free_run.ChatCompletionsConfig.max_retries
        delay = free_run.retry_delay(status, 0, limit, 0.0)
        return ("premature-transport-stop/v1", transport(status, 0, limit, None),
                transport(status, 0, limit, delay), digest([rows, delay]))

    require(metric["stop_reason"] == "turn_limit" and metric["turns"] == len(rows) == budget)
    original, fresh, visible = play(pair, rows, root, budget)
    for old, current in zip(rows, fresh, strict=True):
        if old["outcome"] != current["outcome"]:
            require(old.get("category") == "stale_version" and current["outcome"] == "APPLIED")
            # The corrected verifier accepts the same request on the same prefix.
            # Independently check the disposition against the sealed transition.
            versions = old["request"]["object_versions"]
            require(all(visible[old["turn"] - 1].get(k) == v for k, v in versions.items()))
            transitions = [e for e in pair[0]["events"] if e["action"] == old["request"]["action"]
                           and e["surface"] == old["surface"] and not e.get("duplicate_of")]
            require(any({m["object_id"] for m in e["mutations"]} < set(versions) for e in transitions))
            return ("incorrect-version-rejection/v1", disposition(old["outcome"], "APPLIED"),
                    disposition(current["outcome"], "APPLIED"), digest(fresh[:old["turn"]]))
    require(original.final_state_sha256 == metric["final_state_sha256"] and original.turns == budget)
    corrected, corrected_rows, _ = play(pair, reference, root, budget)
    require([r["outcome"] for r in corrected_rows] == [r["outcome"] for r in reference])
    return ("incomplete-at-budget/v1", completion(original), completion(corrected), digest(corrected_rows))


def group_rows(path):
    grouped = defaultdict(list)
    for line in path.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        grouped[row["episode_id"]].append(row)
    return grouped


def collect(runs: Path, archive: Path):
    seal.verify_frozen(load_json)
    evidence = load_json(seal.EVIDENCE / "gates-2026-08/evidence-manifest.json")
    for name, run in evidence["runs"].items():
        for file, expected in run["artifacts"].items():
            require(file_sha256(runs / name / file) == expected)
    reference = group_rows(runs / "baseline-v2/transcript.jsonl")
    pairs = {e["episode_id"]: (e, c) for e, c in free_run.load_episodes(ASSET_DIR / "episodes_v2")}
    inventory, replays = [], []
    with tempfile.TemporaryDirectory() as scratch:
        root = free_run._evidence_stub_root(Path(scratch))
        for store in (runs, archive):
            require(store.is_dir() and not store.is_symlink())
            for path in sorted(store.glob("*/metrics.json")):
                metrics = load_json(path)
                config = load_json(path.parent / "config.json")
                items = metrics["per_episode"]
                transcript = path.parent / "transcript.jsonl"
                rows = group_rows(transcript)
                require(metrics["episodes"] == config["episode_count"] == len(items) == len(rows))
                require({item["episode_id"] for item in items} == set(rows))
                require(sum(item["complete"] is True for item in items) == metrics["completed"])
                version = digest([config, config["episode_ids_sha256"]])
                run = digest([version, file_sha256(path), file_sha256(transcript)])
                for item in items:
                    if item["complete"] is True:
                        continue
                    require(item["complete"] is False)
                    eid = item["episode_id"]
                    key = digest([run, eid])
                    signature, failed, fixed, corrected_hash = replay(
                        pairs[eid], rows[eid], item, reference[eid], root, config, metrics["policy_telemetry"])
                    rule = seal.CONTROLS[digest(signature)]
                    require(failed == rule.number and fixed is None)
                    inventory.append({"id": key, "run_sha256": run, "version_sha256": version,
                                      "signature_sha256": digest(signature)})
                    replays.append({"id": key, "control": rule.number, "original": "FAIL",
                                    "failed_control": failed, "corrected": "PASS",
                                    "original_sha256": digest([key, rows[eid]]),
                                    "corrected_sha256": digest([key, corrected_hash])})
    require(len({item["id"] for item in inventory}) == len(inventory) > 0)
    return sorted(inventory, key=lambda r: r["id"]), sorted(replays, key=lambda r: r["id"])


def issue(runs: Path, archive: Path, key: Path, out: Path) -> None:
    require(not key.is_symlink() and not key.stat().st_mode & 0o077)
    require(all(not p.resolve().is_relative_to(seal.ROOT) for p in (runs, archive, key, out)))
    revision = seal.release_revision()
    inventory, replays = collect(runs, archive)
    require(digest(inventory) == seal.CENSUS and seal.release_revision() == revision)
    signer = Ed25519PrivateKey.from_private_bytes(key.read_bytes())
    require(signer.public_key().public_bytes_raw().hex() == seal.PUBLIC_KEY)
    payload = {"schema": seal.SCHEMA, "inventory": inventory, "replays": replays,
               "release_revision_sha256": revision}
    payload["signature"] = signer.sign(canonical_bytes(payload)).hex()
    with out.open("x", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("runs", "archive", "key", "out"):
        parser.add_argument("--" + field, type=Path, required=True)
    try:
        issue(**vars(parser.parse_args()))
    except Exception:
        raise SystemExit("CE-SEAL issuance failed. Inspect the authorised store locally.") from None
