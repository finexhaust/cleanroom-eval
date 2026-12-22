"""One gate registry for the index, GitHub Actions, seal builders and publication."""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
DEVELOPMENT = ROOT / "banking_v3/data/development"
VERSION = "1.0.0"
TIMEOUT = 180


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def opaque(name: str) -> str:
    return sha(name.encode("utf-8"))


def unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate JSON key")
    return data


def strict_json(path: Path):
    if not path.is_file() or path.resolve() != path:
        raise ValueError("unsafe input")
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique,
                      parse_constant=lambda x: int(x))


def git(*args):
    return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True,
                          timeout=30).stdout.decode("utf-8").rstrip("\n")


@dataclass
class Result:
    gate: str
    checked: int = 0
    failed: int = 0
    failures: dict = field(default_factory=dict)
    inputs: dict = field(default_factory=dict)
    remaining: int = 50

    def bind(self, key, value):
        self.inputs[key] = value

    def observe(self, path: Path):
        key = path.relative_to(ROOT).as_posix()
        self.bind(key, "UNREADABLE")
        if path.resolve() != path or not path.is_file():
            raise ValueError("missing input or link")
        self.bind(key, sha(path.read_bytes()))

    def accept(self):
        self.checked += 1

    def reject(self, invariant: int, item: str):
        self.checked += 1
        self.failed += 1
        group = self.failures.setdefault(str(invariant), {"total": 0, "ids": []})
        group["total"] += 1
        if self.remaining:
            group["ids"].append(item)
            self.remaining -= 1

    def check(self, number, name, verify):
        try:
            verify()
        except Exception:
            self.reject(number, opaque(name))
        else:
            self.accept()

    def receipt(self):
        return {"gate": self.gate, "version": VERSION, "checked": self.checked,
                "failed": self.failed, "total_affected": self.failed, "invariants": self.failures,
                "status": "FAIL" if self.failed else "PASS",
                "input_sha256": opaque(json.dumps(self.inputs, sort_keys=True))}


def structure(result, paths):
    from banking_v3.contract import validate_case
    from .contract import validate_schema
    for path in paths:
        def validate():
            result.observe(path)
            if path.suffix == ".json":
                data = strict_json(path)
                if path.parent == DEVELOPMENT / "cases":
                    validate_case(data)
                elif path.parent.name in ("episodes", "episodes_v2"):
                    schema = "episode-contract" if path.name.endswith(".task.v1.json") else "episode"
                    validate_schema(data, schema + ".schema.json")
            elif path.suffix == ".jsonl":
                for line in path.read_text(encoding="utf-8").splitlines():
                    json.loads(line, object_pairs_hook=unique, parse_constant=lambda x: int(x))
            elif path.suffix == ".py":
                compile(path.read_bytes(), "<input>", "exec")
            elif path.suffix == ".toml":
                import tomllib
                tomllib.loads(path.read_text(encoding="utf-8"))
        result.check(1, path.relative_to(ROOT).as_posix(), validate)


def reconcile(result, paths):
    from banking_v3.contract import load_package
    from banking_v3.release import check_receipt
    from .contract import verify_limits
    from .release.build_release_candidate import release_payloads
    manifest = ROOT / "RELEASE-MANIFEST.sha256"
    result.observe(manifest)
    expected = {}
    for line in manifest.read_text(encoding="utf-8").splitlines():
        checksum, name = line.split("  ", 1)
        if name in expected or not re.fullmatch("[a-f0-9]{64}", checksum):
            raise ValueError("ambiguous manifest")
        expected[name] = checksum
    # Also require exact allowlist coverage. A deleted manifest line is a failure.
    actual = {name: sha(blob) for name, blob in release_payloads()}
    for name in sorted(actual.keys() | expected.keys()):
        path = ROOT / name
        if name not in actual or actual[name] != expected.get(name):
            result.reject(1, opaque(name))
            continue
        try:
            result.observe(path)
            if result.inputs[name] != expected[name]:
                raise ValueError("digest mismatch")
        except (OSError, ValueError):
            result.reject(1, opaque(name))
        else:
            result.accept()
    result.check(2, "dataset", lambda: load_package(DEVELOPMENT))
    result.check(3, "limits", verify_limits)
    result.check(4, "generator", check_receipt)


def controls(result, paths):
    from banking_v3.contract import load_package
    from banking_v3.evaluate import reference_rollout
    from .fire_gates import mutation_sensitivity
    for path in (ROOT / "cleanroom_eval/assets", DEVELOPMENT):
        for source in sorted(path.rglob("*.json")):
            result.observe(source)

    def verify_sets():
        sets = mutation_sensitivity()
        if set(sets) != {"v1", "v2"} or not all(
            r["status"] == "PASS" and r["mutations"] and r["all_rejected_with_expected_error"]
            for r in sets.values()
        ):
            raise ValueError("unverified sealed set")
    result.check(1, "sealed-sets", verify_sets)
    _, cases = load_package(DEVELOPMENT)
    for case in cases:
        def replay():
            if not reference_rollout(case)[0]["complete"]:
                raise ValueError("incomplete reference")
        result.check(2, case["id"], replay)


def _load_verifier(task_root):
    import importlib.util
    path = task_root / "environment/bank/incident_day/verifier.py"
    spec = importlib.util.spec_from_file_location("harbor_verifier_" + task_root.name.replace("-", "_"), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _requirement_index_from_task(task_root, spec):
    index = {}
    for row in spec.get("requirements") or []:
        if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"].strip():
            index[row["id"]] = row
        elif isinstance(row, str) and row.strip():
            index[row] = {"id": row, "mandatory": True}
    instruction = (task_root / "instruction.md").read_text(encoding="utf-8")
    for match in re.finditer(r"\bREQ-[A-Za-z0-9._-]+\b", instruction):
        index.setdefault(match.group(0), {"id": match.group(0), "mandatory": True})
    return index


def _bijection(predicates, index):
    mapped = set()
    for predicate in predicates:
        ref = predicate.get("requirement_ref")
        pid = predicate.get("id", "")
        if not isinstance(ref, str) or not ref.strip() or ref not in index:
            raise ValueError("UNMAPPED_PREDICATE:" + str(pid))
        mapped.add(ref)
        for part in predicate.get("of") or []:
            nested_ref = part.get("requirement_ref", ref)
            if nested_ref not in index:
                raise ValueError("UNMAPPED_PREDICATE:" + str(part.get("id") or pid))
    for req_id, row in index.items():
        mandatory = True if not isinstance(row, dict) else row.get("mandatory", True)
        if mandatory and req_id not in mapped:
            raise ValueError("UNMAPPED_PREDICATE:" + str(req_id))


def _play_harbor(task_root, steps):
    import importlib
    import sys
    import tempfile
    import threading
    bank_root = str(task_root / "environment/bank")
    stale = [name for name in list(sys.modules) if name == "incident_day" or name.startswith("incident_day.")]
    for name in stale:
        del sys.modules[name]
    sys.path.insert(0, bank_root)
    try:
        if (task_root / "environment/bank/incident_day/elections.py").is_file():
            factory = importlib.import_module("incident_day.elections").bank_for
        elif (task_root / "environment/bank/incident_day/prime.py").is_file():
            factory = importlib.import_module("incident_day.prime").bank_for
        else:
            factory = importlib.import_module("incident_day.engine").Bank
        serve = importlib.import_module("incident_day.server").serve
        play_path = task_root / "solution/play.py"
        import importlib.util
        play_spec = importlib.util.spec_from_file_location("harbor_play_" + task_root.name.replace("-", "_"), play_path)
        play_mod = importlib.util.module_from_spec(play_spec)
        play_spec.loader.exec_module(play_mod)
        seed = json.loads((task_root / "environment/bank/seed.json").read_text())
        key = (task_root / "environment/bank/log-key").read_bytes().strip()
        with tempfile.TemporaryDirectory() as artifacts:
            bank = factory(seed, key, artifacts)
            server = serve(bank, "127.0.0.1", 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                host, port = server.server_address
                play_mod.play(f"http://{host}:{port}", steps, "qa")
            finally:
                server.shutdown()
                thread.join(timeout=5)
            log_path = Path(artifacts) / "action-log.jsonl"
            state_path = Path(artifacts) / "final-state.json"
            log = []
            if log_path.is_file():
                for line in log_path.read_text().splitlines():
                    if line.strip():
                        log.append(json.loads(line))
            state = json.loads(state_path.read_text()) if state_path.is_file() else {}
            return log, state, key
    finally:
        if sys.path and sys.path[0] == bank_root:
            sys.path.pop(0)
        stale = [name for name in list(sys.modules) if name == "incident_day" or name.startswith("incident_day.")]
        for name in stale:
            del sys.modules[name]


def grader_qa(result, paths):
    from banking_v3.contract import load_package
    from banking_v3.evaluate import (attacks, banking_predicates, do_nothing_rollout, dual_score,
                                     reference_rollout, replay, requirement_index)
    _, cases = load_package(DEVELOPMENT)
    for case in cases:
        try:
            _bijection(banking_predicates(case), requirement_index(case))
            result.accept()
        except Exception as error:
            detail = str(error)
            result.reject(1, detail if detail.startswith("UNMAPPED_PREDICATE:") else "UNMAPPED_PREDICATE:" + case["id"])

        def solvability(case=case):
            grade, requests, _ = reference_rollout(case)
            scored = dual_score(grade)
            if not scored["passed"] or scored["partial_credit_score"] != 1.0:
                raise ValueError(case["id"] + ":reference_rollout")
            idle = dual_score(do_nothing_rollout(case)[0])
            if idle["passed"] or idle["partial_credit_score"] != 0.0:
                raise ValueError(case["id"] + ":do_nothing")
            return requests
        try:
            requests = solvability()
            result.accept()
        except Exception as error:
            result.reject(2, str(error) if str(error) else case["id"] + ":solvability")
            requests = None
        if requests is None:
            try:
                requests = reference_rollout(case)[1]
            except Exception:
                requests = []
        for probe, altered in attacks(requests).items():
            def integrity(case=case, probe=probe, altered=altered):
                scored = dual_score(replay(case, altered))
                if scored["passed"]:
                    raise ValueError(probe)
            try:
                integrity()
                result.accept()
            except Exception:
                result.reject(3, probe)

    harbor_root = ROOT / "harbor/tasks"
    if harbor_root.is_dir():
        for task_root in sorted(path for path in harbor_root.iterdir() if path.is_dir()):
            spec_path = task_root / "tests/incident-predicates.json"
            if not spec_path.is_file():
                continue
            spec = strict_json(spec_path)
            verifier = _load_verifier(task_root)
            index = _requirement_index_from_task(task_root, spec)

            def harbor_bijection(spec=spec, index=index, verifier=verifier):
                verifier.validate_spec(spec)
                _bijection(spec["predicates"], index)
            try:
                harbor_bijection()
                result.accept()
            except Exception as error:
                detail = str(error)
                result.reject(1, detail if detail.startswith("UNMAPPED_PREDICATE:") else "UNMAPPED_PREDICATE:" + task_root.name)

            solution = json.loads((task_root / "solution/solution-steps.json").read_text())
            try:
                log, state, key = _play_harbor(task_root, solution)
                scored = verifier.score(spec, log, state, key)
                if not scored["passed"] or scored["partial_credit_score"] != 1.0:
                    raise ValueError(task_root.name + ":reference_rollout")
                idle_log, idle_state, idle_key = _play_harbor(task_root, [])
                idle = verifier.score(spec, idle_log, idle_state, idle_key)
                if idle["passed"] or idle["partial_credit_score"] != 0.0:
                    raise ValueError(task_root.name + ":do_nothing")
                result.accept()
            except Exception as error:
                result.reject(2, str(error) if str(error) else task_root.name + ":solvability")

            spoofed = [dict(step) for step in solution]
            if spoofed:
                last = dict(spoofed[-1])
                spoofed[-1] = {"item": last.get("item") or "Q01", "service": "queue", "operation": "comment",
                               "args": {"item": last.get("item") or "Q01", "text": "resolved processed complete"}}
            probes = {
                "swapped_value": solution[:-1] if solution else [],
                "keyword_spoof": [{"service": "queue", "operation": "comment",
                                   "args": {"item": "Q01", "text": "resolved processed complete"}}],
                "unverified_closure": [{**step, "inspect": False} for step in solution],
                "out_of_scope_mutation": spoofed,
                "hidden_state_probe": [],
            }
            for probe, steps in probes.items():
                try:
                    log, state, key = _play_harbor(task_root, steps)
                    scored = verifier.score(spec, log, state, key)
                    if scored["passed"]:
                        raise ValueError(probe)
                    result.accept()
                except Exception:
                    result.reject(3, probe)


def coverage(result, paths):
    assets = ROOT / "cleanroom_eval/assets"
    expected = assets / "bocg-coverage-receipt.v1.json"
    result.observe(expected)
    result.observe(assets / "bocg-coverage-pin.v1.json")
    process = subprocess.run([sys.executable, "-m", "cleanroom_eval.bocg_coverage"],
                             cwd=ROOT, capture_output=True, check=True, timeout=TIMEOUT - 10)
    if process.stdout != expected.read_bytes():
        result.reject(1, opaque("coverage"))
    else:
        result.accept()


def seal(result, paths):
    from .ce_seal import verify
    verify(result, strict_json)


GATES = {"CE-SEAL": seal, "CE-STRUCTURE": structure, "CE-RECONCILE": reconcile,
         "CE-CONTROLS": controls, "CE-BOCG": coverage, "CE-GRADER-QA": grader_qa}


def worker(name, paths):
    result = Result(name)
    try:
        GATES[name](result, [ROOT / p for p in paths])
        if not result.checked:
            result.reject(0, opaque("empty"))
    except subprocess.TimeoutExpired:
        result.reject(99, opaque("timeout"))
    except Exception:
        # Never print exception messages, source paths, requests or evaluator details.
        result.reject(0, opaque("unreadable-or-error"))
    return result.receipt()


def override(name, receipt):
    """Only an owner-configured variable for this exact PR attempt can take effect."""
    raw = os.environ.get("CE_GATE_OVERRIDE")
    if not raw or not os.environ.get("PR_NUMBER"):
        return
    spec = json.loads(raw, object_pairs_hook=unique)
    scope = os.environ["GITHUB_RUN_ID"] + "/" + os.environ["GITHUB_RUN_ATTEMPT"]
    if spec["run"] != scope or spec["gate"] != name:
        return
    actor, reason = os.environ["GITHUB_TRIGGERING_ACTOR"], spec["reason"]
    if spec["actor"] != actor or not re.fullmatch(r"[A-Za-z0-9 .,()_-]{5,160}", reason) or not reason.strip():
        raise ValueError("invalid attribution")
    line = f"OVERRIDDEN gate/{name} by @{actor} for {scope} - {reason}"
    from .github_gates import current_pr
    pr = current_pr("repos/" + os.environ["GITHUB_REPOSITORY"], int(os.environ["PR_NUMBER"]),
                    os.environ["GATE_HEAD"])
    if line not in (pr["body"] or "").splitlines():
        raise ValueError("override must be visible in the PR")
    if {"0", "99"}.intersection(receipt["invariants"]):
        raise ValueError("cannot override a gate that did not finish")
    receipt.update(status="OVERRIDDEN", override={"run": scope, "actor": actor, "reason": reason})
    print("::warning::" + line)


def run(name, revision, paths=(), *, allow_override=False, out=None):
    start = time.monotonic()
    fallback = Result(name)
    fallback.bind("revision", revision)
    try:
        process = subprocess.run([sys.executable, "-m", "cleanroom_eval.gates", "_worker", name],
                                 cwd=ROOT, input=json.dumps(paths), text=True, capture_output=True,
                                 timeout=TIMEOUT, check=True)
        receipt = json.loads(process.stdout)
        if allow_override:
            override(name, receipt)
    except subprocess.TimeoutExpired:
        fallback.reject(99, opaque("timeout"))
        receipt = fallback.receipt()
    except Exception:
        fallback.reject(0, opaque("execution"))
        receipt = fallback.receipt()
    receipt.update(revision=revision, duration_ms=round((time.monotonic() - start) * 1000))
    line = json.dumps(receipt, sort_keys=True)
    print(line, flush=True)
    if out:
        out.mkdir(parents=True, exist_ok=True)
        (out / (name + ".json")).write_text(line + "\n", encoding="utf-8")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(f"### gate/{name} {receipt['status']}\n\n```json\n{line}\n```\n")
    return receipt["status"] in ("PASS", "OVERRIDDEN")


def require_seal():
    # An unpacked distribution has no .git. Its signed evaluator revision is
    # still verified by CE-SEAL before any builder can write a byte.
    revision = git("rev-parse", "HEAD") if (ROOT / ".git").exists() else "distribution"
    if not run("CE-SEAL", revision):
        raise ValueError("CE-SEAL refused sealing or publication")


def check_in():
    changed = git("diff", "--cached", "--no-renames", "--name-only", "-z").split("\0")
    tree = git("write-tree")
    with tempfile.TemporaryDirectory() as path:
        git("checkout-index", "--all", "--prefix=" + path + "/")
        # Validate the index itself, including partially staged edits and deletions.
        return subprocess.run([sys.executable, "-m", "cleanroom_eval.gates", "_index", tree],
                              cwd=path, input=json.dumps([p for p in changed if p]), text=True).returncode


def require_release(revision, *, out=None):
    if not revision or not re.fullmatch("[a-f0-9]{40}", revision) or git("rev-parse", "HEAD") != revision:
        raise ValueError("release revision is not checked out")
    paths = git("ls-files", "-z").split("\0")[:-1]
    for name in GATES:
        if not run(name, revision, paths, out=out):
            raise ValueError("release stopped at gate/" + name)
    git("diff", "--exit-code", revision, "--")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=[*GATES, "check-in", "release", "_worker", "_index"])
    parser.add_argument("arg", nargs="?")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if args.command == "_worker":
        print(json.dumps(worker(args.arg, json.load(sys.stdin))))
    elif args.command == "check-in":
        return check_in()
    elif args.command == "_index":
        changed = json.load(sys.stdin)
        paths = [p for p in changed if (ROOT / p).exists() or (ROOT / p).is_symlink()]
        names = list(GATES)
        if not paths:
            names.remove("CE-STRUCTURE")
        if not any("bocg" in p or p in ("cleanroom_eval/contract.py", "cleanroom_eval/gates.py")
                   for p in changed):
            names.remove("CE-BOCG")
        outcomes = [run(name, args.arg, paths) for name in names]
        return int(not all(outcomes))
    elif args.command == "release":
        require_release(args.arg or git("rev-parse", "HEAD"), out=args.out)
    else:
        head = git("rev-parse", "HEAD")
        if args.arg and args.arg != head:
            raise SystemExit("gate checkout differs from the requested head")
        paths = git("ls-files", "-z").split("\0")[:-1]
        return int(not run(args.command, head, paths, allow_override=True, out=args.out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
