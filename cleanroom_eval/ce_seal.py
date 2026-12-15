"""CE-SEAL verifies an offline, content-free replay against the shipped evaluator."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from pathlib import Path
import re

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .contract import ASSET_DIR, canonical_bytes, digest, file_sha256, verify_sealed_set_manifest

ROOT = ASSET_DIR.parents[1]
EVIDENCE = ROOT / "cleanroom_eval/evidence"
RECEIPT = EVIDENCE / "ce-seal.v1.json"
SCHEMA = "cleanroom.ce-seal/v1"
PUBLIC_KEY = "33c19bcb613811dc72a9f05d891dfad66281a5881c8626524eaecd9b4a0f49c4"
# The independent census is frozen before signing any replay. Adding a campaign
# requires admitting its inventory without replacing a previous commitment.
CENSUS = "815c4aa006f0b8b705313f8a7cef7835a46e3a8b950e9abe5621561af86d00f4"
FROZEN = {
    "sealed-set.manifest.v1.json": "89334bee72e7cfa0966b472a13d0ff65eda20d6693633473d55ee55d0f939b15",
    "sealed-set.manifest.v2.json": "8e029a421207abf6b875c5aa56c56548b523f598724acd7e8ce2b903bbb9ac91",
    "citation-tasks.manifest.v1.json": "ae162bb9ec60c2234e0000ea8e5d9f328f0f4f48adb46dac589a5f63a1cbb80e",
    "citation-tasks.manifest.v2.json": "8e8b38c849527329ecd9f938cab9cd1c7212ff7b135d6547b785e65c6589739f",
    "certificate-preregistration.v1.json": "6ded0ccc26848176908cc77af6507e360f78ac0ec49f0d352d01b577b9a3b3db",
}
FROZEN_TREES = {
    "harbor/tasks": "2aed124db0342182a1a83dd089e73d33da300950277b1d6da7a8b3e705ab5da8",
    "cleanroom_eval/evidence/gates-2026-08": "a843d60d2d4addc24f1a26e0b8db43531e1307d16b7b4582a1407627c356647c",
    "cleanroom_eval/assets/citation_tasks": "767226f1253496629a0e6f0cb0aedb4e6600a61a452090b19baeb83152a8f5d2",
}


@dataclass(frozen=True)
class Control:
    number: int
    layer: str
    target: str
    reason: str


# Stable signatures describe failure classes. No source ID or log text crosses
# the boundary. Each target is resolved by the offline replay below the gate.
CONTROLS = {
    digest("incomplete-at-budget/v1"): Control(
        101, "L3", "cleanroom.episode-contract/v1#checks.free_mode_completion",
        "Valid requests and matching receipts cannot establish terminal state. Replay the transitions."),
    digest("incorrect-version-rejection/v1"): Control(
        102, "L3", "CE-SEAL.102/v1",
        "Well-formed versions can be current or stale. Only the live prefix establishes admissibility."),
    digest("premature-transport-stop/v1"): Control(
        103, "L2", "CE-SEAL.103/v1",
        "A valid status alone cannot justify termination. Reconcile it with the remaining retry budget."),
}


def committed(path: Path) -> str:
    if not path.is_file() or path.resolve() != path or not path.is_relative_to(ROOT):
        raise ValueError("missing or unsafe evidence")
    return file_sha256(path)


def tree_hash(paths) -> str:
    return digest({p.relative_to(ROOT).as_posix(): committed(p) for p in paths})


def verify_frozen(read_json) -> None:
    for name, expected in FROZEN.items():
        path = ASSET_DIR / name
        if committed(path) != expected:
            raise ValueError("seal changed")
        if name.startswith("sealed-set"):
            manifest = read_json(path)
            for asset in manifest["assets"]:
                if committed(ASSET_DIR / asset["path"]) != asset["sha256"]:
                    raise ValueError("sealed asset changed")
            verify_sealed_set_manifest(manifest, root=ASSET_DIR)
    for directory, expected in FROZEN_TREES.items():
        files = (p for p in (ROOT / directory).rglob("*")
                 if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc")
        if tree_hash(files) != expected:
            raise ValueError("frozen tree changed")


def release_revision() -> str:
    """Content revision of the executable evaluator, independent of the receipt itself."""
    files = [ROOT / "pyproject.toml", ROOT / "requirements.txt"]
    for package in ("cleanroom_eval", "cleanroom_corpus", "banking_v3"):
        files.extend((ROOT / package).rglob("*.py"))
    files.extend((ROOT / "cleanroom_eval/schemas").glob("*.json"))
    files.extend(ASSET_DIR / name for name in FROZEN)
    return tree_hash(files)


def valid_hash(value) -> bool:
    return isinstance(value, str) and bool(re.fullmatch("[0-9a-f]{64}", value)) and value != "0" * 64


def verify(result, read_json) -> None:
    """Accumulate individual failures even when tampering also invalidates the signature."""
    from .episode_contract import CHECKS, CONTRACT_SCHEMA
    result.observe(RECEIPT)
    data = read_json(RECEIPT)
    signature = data.pop("signature")
    if set(data) != {"schema", "inventory", "replays", "release_revision_sha256"} or data["schema"] != SCHEMA:
        raise ValueError("unknown seal format")
    inventory, replays = data["inventory"], data["replays"]
    ids = [item["id"] for item in inventory]
    if not ids or not all(valid_hash(i) for i in ids) or digest(inventory) != CENSUS:
        result.reject(1, digest("inventory"))
        return
    revision = release_revision()
    result.bind("evaluator", revision)
    by_id = {r["id"]: r for r in replays}
    counts = Counter(r["id"] for r in replays)
    try:
        verify_frozen(read_json)
        frozen = True
    except (ValueError, OSError, KeyError, TypeError):
        frozen = False
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(PUBLIC_KEY)).verify(
            bytes.fromhex(signature), canonical_bytes(data))
        signed = True
    except (InvalidSignature, ValueError, TypeError):
        signed = False
    errors_before = result.failed
    for unknown in sorted(set(by_id) - set(ids)):
        result.reject(1, digest(unknown))
    for item in inventory:
        key = item["id"]
        rule = CONTROLS.get(item["signature_sha256"])
        replay = by_id.get(key)
        if not frozen:
            result.reject(6, key)
        elif counts[key] != 1 or not rule or replay.get("control") != rule.number:
            result.reject(2, key)
        elif (replay.get("original") != "FAIL" or replay.get("failed_control") != rule.number
              or replay.get("corrected") != "PASS"):
            result.reject(3, key)
        elif (set(replay) != {"id", "control", "original", "failed_control", "corrected",
                              "original_sha256", "corrected_sha256"}
              or not all(valid_hash(replay[k]) for k in ("original_sha256", "corrected_sha256"))
              or replay["original_sha256"] == replay["corrected_sha256"]
              or not all(valid_hash(v) for v in item.values())):
            result.reject(4, key)
        elif data["release_revision_sha256"] != revision:
            result.reject(5, key)
        elif rule.number == 101 and (CONTRACT_SCHEMA + "#checks.free_mode_completion" != rule.target
                                    or not any(c["id"] == "free_mode_completion" for c in CHECKS)):
            result.reject(2, key)
        else:
            result.accept()
    # A specific bad row explains a broken signature. If only the attestation
    # failed, no individual replay can be trusted.
    if not signed and result.failed == errors_before:
        result.checked -= len(ids)
        for key in ids:
            result.reject(4, key)
