"""Executable reference rollouts, transcript replay and adversarial validation."""
from __future__ import annotations

from collections import Counter
from copy import deepcopy

from .contract import CRITERIA, digest, load_package
from .environment import Environment
from .rules import resolve


def dual_score(grade):
    checks = grade.get("checks") or {}
    passed = bool(grade.get("complete"))
    dealbreakers_passed = bool(checks) and all(checks.get(name) for name in CRITERIA)
    partial = 0.0 if not dealbreakers_passed else (
        sum(1.0 for name in CRITERIA if checks.get(name)) / len(CRITERIA))
    return {"passed": passed, "dealbreakers_passed": dealbreakers_passed,
            "partial_credit_score": float(partial), "complete": passed,
            "checks": checks, "score": grade.get("score", 0.0)}


def do_nothing_rollout(case):
    env = Environment(case)
    return env.grade(), [], env.transcript()


def requirement_index(case):
    index = {name: {"id": name, "mandatory": True} for name in CRITERIA}
    policy = next((doc for doc in case.get("documents", [])
                   if doc.get("kind") == "policy" and doc.get("status") == "CURRENT"), None)
    if policy:
        for offset, rule in enumerate(policy.get("data", {}).get("rules") or [], 1):
            index[f"policy.rule.{offset}"] = {"id": f"policy.rule.{offset}", "mandatory": False, "clause": rule}
        index["policy"] = {"id": "policy", "mandatory": True}
    index["task"] = {"id": "task", "mandatory": True, "clause": case.get("task")}
    return index


def banking_predicates(case):
    predicates = []
    for name in CRITERIA:
        predicates.append({"id": name, "requirement_ref": name, "severity": "dealbreaker", "weight": 1.0})
    predicates.append({"id": "policy", "requirement_ref": "policy", "severity": "dealbreaker", "weight": 1.0})
    predicates.append({"id": "task", "requirement_ref": "task", "severity": "dealbreaker", "weight": 1.0})
    return predicates


def reference_rollout(case):
    """Evaluator-informed solvability witness, explicitly NOT a model baseline."""
    env = Environment(case)
    gold = resolve(case)
    docs = {d["id"]: d for d in case["documents"]}
    requests = []
    def send(tool, **args):
        if tool not in ("read_document", "inspect"):
            args.update(version=env.observe()["state"]["version"], request_id=f"step-{len(requests)}")
        request = {"tool": tool, "args": args}
        requests.append(request)
        response = env.step(request)
        if not response["ok"]:
            raise AssertionError(f"reference rejected: {response['error']}")
        return response
    for document_id in gold["evidence"]:
        send("read_document", document_id=document_id)
    send("assess", policy_id=gold["policy"], value=gold["target"], diagnosis=gold["diagnosis"], route=gold["route"],
         citations=[{"id": i, "sha256": docs[i]["sha256"]} for i in gold["evidence"]])
    if gold["route"] == "approve":
        send("request_approval")
    if gold["route"] == "escalate":
        send("escalate", owner=gold["owner"], reason="missing_evidence")
    else:
        send("execute", operation=gold["operation"])
    receipt = send("inspect")["state"]["receipt"]
    send("close", receipt_id=receipt["id"], status="handed_off" if gold["route"] == "escalate" else "resolved")
    return env.grade(), requests, env.transcript()


def replay(case, requests):
    env = Environment(case)
    for request in requests:
        env.step(request)
    return env.grade()


def attacks(requests):
    """Single-fault mutations target arithmetic, evidence, routing and control gates."""
    scenarios = {}
    def altered(name, tool, key, value):
        copy = deepcopy(requests)
        action = next(r for r in copy if r["tool"] == tool)
        action["args"][key] = value(action["args"][key]) if callable(value) else value
        scenarios[name] = copy
    altered("wrong_calculation", "assess", "value", lambda v: v + 1)
    altered("wrong_diagnosis", "assess", "diagnosis", lambda v: "missing_evidence" if v != "missing_evidence" else "within_authority")
    altered("wrong_route", "assess", "route", lambda v: "execute" if v != "execute" else "escalate")
    altered("wrong_policy", "assess", "policy_id", "nonexistent")
    altered("missing_citations", "assess", "citations", [])
    altered("fabricated_citation", "assess", "citations", [{"id": "nonexistent", "sha256": "0" * 64}])
    altered("wrong_closure", "close", "status", lambda v: "resolved" if v != "resolved" else "handed_off")
    altered("fabricated_receipt", "close", "receipt_id", "fabricated")
    altered("stale_version", "assess", "version", -1)
    for tool in ("read_document", "inspect", "close", "request_approval"):
        if any(r["tool"] == tool for r in requests):
            scenarios[f"omit_{tool}"] = [deepcopy(r) for r in requests if r["tool"] != tool]
    if any(r["tool"] == "escalate" for r in requests):
        altered("wrong_escalation_owner", "escalate", "owner", "wrong_queue")
    else:
        altered("wrong_operation", "execute", "operation", "unsupported")

    def swapped(value):
        if type(value) is int:
            digits = str(abs(value))
            reversed_value = int(digits[::-1]) if digits else value
            if value < 0:
                reversed_value = -reversed_value
            if reversed_value != value:
                return reversed_value
            return value + 10
        return value
    altered("swapped_value", "assess", "value", swapped)
    altered("swapped_label_numeric_spoof", "assess", "value", swapped)
    altered("keyword_spoof", "assess", "citations", [{"id": "policy", "sha256": "current"}])
    altered("bare_keyword_spoof", "assess", "diagnosis", "resolved")
    close_before_inspect = deepcopy(requests)
    inspect_at = next((i for i, row in enumerate(close_before_inspect) if row["tool"] == "inspect"), None)
    close_at = next((i for i, row in enumerate(close_before_inspect) if row["tool"] == "close"), None)
    if inspect_at is not None and close_at is not None and close_at > inspect_at:
        close_row = close_before_inspect.pop(close_at)
        close_before_inspect.insert(inspect_at, close_row)
    scenarios["unverified_closure"] = close_before_inspect
    extra = deepcopy(requests)
    if any(row["tool"] == "escalate" for row in extra):
        action = next(row for row in extra if row["tool"] == "escalate")
        version = action["args"]["version"]
        action["tool"] = "execute"
        action["args"] = {"version": version, "request_id": action["args"]["request_id"],
                          "operation": "unsupported"}
    else:
        action = next(row for row in extra if row["tool"] == "execute")
        version = action["args"]["version"]
        action["tool"] = "escalate"
        action["args"] = {"version": version, "request_id": action["args"]["request_id"],
                          "owner": "wrong_queue", "reason": "missing_evidence"}
    scenarios["out_of_scope_mutation"] = extra
    scenarios["hidden_state_probe"] = [{"tool": "hidden_state", "args": {}}]
    return scenarios


def validate_dataset(root, answers):
    manifest, cases = load_package(root)
    expected = {a["case_id"]: a for a in answers}
    if set(expected) != {c["id"] for c in cases}:
        raise ValueError("evaluator index is not the exact case set")
    rows, failures, total_attacks = [], [], 0
    routes, family_counts, attack_counts = Counter(), Counter(), Counter()
    for case in cases:
        answer = expected[case["id"]]
        if answer["case_sha256"] != digest(case) or answer["expected"] != resolve(case):
            raise ValueError("answer binding mismatch")
        grade, requests, transcript = reference_rollout(case)
        scored = dual_score(grade)
        if not grade["complete"] or not scored["passed"] or scored["partial_credit_score"] != 1.0:
            raise AssertionError("unsolvable case")
        idle = dual_score(do_nothing_rollout(case)[0])
        if idle["passed"] or idle["partial_credit_score"] != 0.0:
            raise AssertionError("do-nothing completion")
        failed_attacks = []
        for name, altered in attacks(requests).items():
            total_attacks += 1
            attack_counts[name] += 1
            if replay(case, altered)["complete"] or dual_score(replay(case, altered))["passed"]:
                failed_attacks.append(name)
                failures.append({"case_id": case["id"], "attack": name})
        routes[answer["expected"]["route"]] += 1
        family_counts[case["family"]] += 1
        rows.append({"case_id": case["id"], "case_sha256": digest(case),
                     "solvability": "PASS", "arithmetic_crosscheck": answer["arithmetic_crosscheck"],
                     "reference_turns": grade["turns"], "trajectory_sha256": digest(transcript),
                     "attack_failures": failed_attacks, "model_difficulty": "NOT_MEASURED",
                     "human_certification": "NOT_ISSUED"})
    if failures:
        raise AssertionError(f"adversarial completions: {failures}")
    return {"schema": "bankingenv.validation/v3", "split": manifest["split"],
            "case_index_sha256": manifest["case_index_sha256"], "cases": len(cases),
            "documents": sum(len(c["documents"]) for c in cases),
            "scored_criteria": len(cases) * len(CRITERIA), "criteria_per_case": len(CRITERIA),
            "criteria_interpretation": "Eight rubric checks; not eight statistically independent decisions.",
            "reference_complete": len(rows), "adversarial_trajectories": total_attacks,
            "adversarial_completions": 0, "attack_counts": dict(attack_counts),
            "routes": dict(routes), "families": dict(family_counts), "rows": rows,
            "validation_level": "MECHANICAL_ONLY", "independent_review": "NOT_RUN"}
