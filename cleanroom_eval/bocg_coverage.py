"""Evaluate the published BOCG proposal pack against its release contract."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from hashlib import sha256
import json
from pathlib import Path
import re
from urllib.request import urlopen

from jsonschema import Draft202012Validator, ValidationError

from .contract import ASSET_DIR, ContractError, digest, file_sha256, load_json


REPOSITORY = "finexhaust/bankingops-coverage-grid"
PIN_PATH = ASSET_DIR / "bocg-coverage-pin.v1.json"
DRAFT = "reference/regulatory-coverage-draft-manifest.v0.json"
DEFINITIONS = "reference/regulatory-coverage-proposals.v0.json"
CITATIONS = "reference/regulatory-coverage-citations.v0.json"
CELL_SCHEMA = "specs/control-point-cell.schema.json"
CELL_PATH = re.compile(r"cells/(cp_[a-z0-9_]+)\.json")
CELL_ROLE = "proposed-control-point-cell"
INVARIANTS = {
    "semantic_ceiling": "control_point",
    "occurrence_claims_permitted": False,
    "institution_specific_workflow_permitted": False,
    "mappings_are_identity": False,
}


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ContractError(message)


def _manifest(data: dict) -> dict[str, dict]:
    payload = {key: value for key, value in data.items() if key != "manifest_sha256"}
    _require(digest(payload) == data["manifest_sha256"], "manifest payload digest differs")
    artifacts = data["artifacts"]
    _require(digest(artifacts) == data["aggregate_sha256"], "artifact aggregate digest differs")
    paths = {row["path"]: row for row in artifacts}
    _require(len(paths) == len(artifacts), "manifest contains repeated paths")
    _require(data["invariants"] == INVARIANTS, "manifest changes the semantic boundary")
    return paths


def _provisional(data: dict, schema: str) -> None:
    _require(data["schema"] == schema, f"unsupported schema for {schema}")
    _require(data["status"] == "PROPOSED" and data["provisional"] is True,
             f"{schema} must remain provisional")


def evaluate(pin: dict, manifest_bytes: bytes, read_artifact: Callable[[str], bytes]) -> dict:
    """Verify the published proposal artifacts and evaluate every cell binding."""
    _require(sha256(manifest_bytes).hexdigest() == pin["manifest_file_sha256"],
             "release manifest file digest differs from the pin")
    release = json.loads(manifest_bytes)
    _require(release["schema"] == "bankingops-coverage-grid.release-manifest.v1",
             "unsupported BOCG release manifest")
    for key in ("repository", "tag", "commit_sha"):
        _require(release["release"][key] == pin[key], f"released {key} differs from the pin")
    _require(release["manifest_sha256"] == pin["manifest_sha256"],
             "release manifest payload digest differs from the pin")
    released = _manifest(release)

    def verified_artifact(path: str, role: str) -> dict:
        row = released[path]
        _require(row["role"] == role, f"{path} has an unexpected release role")
        raw = read_artifact(path)
        _require(len(raw) == row["size_bytes"] and sha256(raw).hexdigest() == row["sha256"],
                 f"released bytes differ for {path}")
        return json.loads(raw)

    draft = verified_artifact(DRAFT, "proposed-regulatory-coverage-manifest")
    _provisional(draft, "bocg.regulatory-coverage-draft-manifest/v0")
    pack = _manifest(draft)
    for path, metadata in pack.items():
        _require(released.get(path) == metadata, f"draft and release metadata differ for {path}")
    proposal_paths = {path for path in pack if CELL_PATH.fullmatch(path)}
    _require(set(pack) == proposal_paths | {DEFINITIONS, CITATIONS}, "unexpected proposal pack members")
    _require(len(proposal_paths) == pin["proposal_count"], "released proposal count differs from the pin")

    proposals = verified_artifact(DEFINITIONS, "proposed-regulatory-coverage-definitions")
    _provisional(proposals, "bocg.regulatory-coverage-proposals/v0")
    _require(proposals["citation_artifact"] == CITATIONS, "proposal citation artifact differs")
    registry = verified_artifact(CITATIONS, "provisional-regulatory-citations")
    _provisional(registry, "bocg.regulatory-coverage-citations/v0")
    citations = registry["citations"]
    _require(all(row["verification_status"] == "agent_sourced" and row["url"].startswith("https://")
                 for row in citations.values()), "citation registry status or URL differs")

    groups = ("jurisdictions", "regulators", "layers", "clocks", "role_references", "obligations_by_cell")
    for group in groups:
        for identifier, row in proposals[group].items():
            _require(row["provisional"] is True and row["citation_status"] == "agent_sourced",
                     f"{identifier} must retain its provisional source status")
            _require(bool(row["citation_ids"]) and set(row["citation_ids"]) <= citations.keys(),
                     f"{identifier} has missing citation references")
    layers = proposals["layers"]
    clocks = proposals["clocks"]
    obligations = proposals["obligations_by_cell"]
    _require(all(clock["layer_id"] in layers for clock in clocks.values()), "clock has no governing layer")

    jurisdictions = proposals["jurisdictions"]
    regulators = proposals["regulators"]
    sites = proposals["operating_point_examples"]
    for identifier, layer in layers.items():
        jurisdiction = layer["jurisdiction"]
        regulator = regulators.get(layer["regulator"], {})
        _require(jurisdiction in jurisdictions and regulator.get("jurisdiction") == jurisdiction,
                 f"{identifier} regulator and jurisdiction differ")
        for site_id in layer["geographic_context_examples"]:
            site = sites.get(site_id, {})
            _require(site.get("jurisdiction") == jurisdiction and site.get("provisional") is True
                     and site.get("close_of_business_local") is None,
                     f"{identifier} has a mismatched or asserted local operating point")
    for identifier, role in proposals["role_references"].items():
        _require(role["consumer_role_holding_required"] is True and set(role["candidate_layers"]) <= layers.keys(),
                 f"{identifier} has an unbound role or unknown candidate layer")
    _require(proposal_paths == {f"cells/{identifier}.json" for identifier in obligations},
             "proposal obligations and released cells differ")

    validator = Draft202012Validator(verified_artifact(CELL_SCHEMA, "json-schema"),
                                     format_checker=Draft202012Validator.FORMAT_CHECKER)
    inline_fields = ("source_name", "url", "clause", "accessed")
    results = []
    for identifier, obligation in sorted(obligations.items()):
        path = f"cells/{identifier}.json"
        cell = verified_artifact(path, CELL_ROLE)
        validator.validate(cell)
        _require(cell["cell_id"] == obligation["proposed_cell_id"] == identifier,
                 f"{identifier} cell identity differs")
        _require(cell["status"] == "PROPOSED" and cell["methods"]["curated_by"] is None
                 and obligation["applicability_status"] == "provisional",
                 f"{identifier} must remain a proposal")
        _require(cell["control_point"] == obligation["statement"],
                 f"{identifier} statement differs from its released cell")
        layer = obligation["layer_id"]
        clock = obligation["clock_id"]
        _require(layer in layers and (clock is None or clocks.get(clock, {}).get("layer_id") == layer),
                 f"{identifier} has an incompatible layer or clock")
        cited = {tuple(citations[ref][key] for key in inline_fields) for ref in obligation["citation_ids"]}
        inline = {tuple(ref[key] for key in inline_fields) for ref in cell["citations"]}
        _require(bool(inline) and inline <= cited, f"{identifier} cell citations differ from the registry")
        results.append({
            "cell_id": identifier,
            "cell_sha256": released[path]["sha256"],
            "cell_status": cell["status"],
            "layer_id": layer,
            "clock_id": clock,
            "citation_count": len(inline),
            "result": "PASS",
        })

    return {
        "schema": "cleanroom.bocg-coverage-evaluation/v1",
        "status": "PASS",
        "evidence_class": "MECHANICAL_RELEASE_CONFORMANCE",
        "evaluator_sha256": file_sha256(Path(__file__)),
        "bocg_release": pin,
        "draft_manifest_sha256": draft["manifest_sha256"],
        "proposals_evaluated": len(results),
        "proposals_passed": len(results),
        "citation_registry_entries": len(citations),
        "results": results,
    }


def _download(url: str) -> bytes:
    with urlopen(url, timeout=20) as response:
        return response.read()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pin", type=Path, default=PIN_PATH)
    args = parser.parse_args()
    try:
        pin = load_json(args.pin)
        _require(pin["repository"] == REPOSITORY, "unexpected BOCG repository")
        _require(bool(re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", pin["tag"])), "invalid BOCG tag")
        _require(bool(re.fullmatch(r"[0-9a-f]{40}", pin["commit_sha"])), "invalid BOCG commit")
        assets = f"https://github.com/{REPOSITORY}/releases/download/{pin['tag']}"
        source = f"https://raw.githubusercontent.com/{REPOSITORY}/{pin['commit_sha']}"

        def read_artifact(path: str) -> bytes:
            if path in (DRAFT, DEFINITIONS, CITATIONS):
                return _download(f"{assets}/{Path(path).name}")
            return _download(f"{source}/{path}")

        result = evaluate(pin, _download(f"{assets}/bocg-release-manifest.json"), read_artifact)
    except (OSError, ValueError, KeyError, TypeError, ValidationError) as exc:
        parser.exit(1, f"BOCG evaluation failed: {exc}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
