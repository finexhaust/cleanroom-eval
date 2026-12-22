"""Read-only GitHub checks. Never execute review text or use a write token."""
from __future__ import annotations

import argparse
from collections import Counter
import json
import os
import re
import subprocess
import time
from urllib.parse import quote

from .gates import GATES, Result, git, opaque

LAYERS = {
    "CE-STRUCTURE.1": "L1",
    **{f"CE-RECONCILE.{n}": "L2" for n in range(1, 5)},
    "CE-BOCG.1": "L2",
    "CE-CONTROLS.1": "L3", "CE-CONTROLS.2": "L3",
    "CE-GRADER-QA.1": "L3", "CE-GRADER-QA.2": "L3", "CE-GRADER-QA.3": "L3",
    **{f"CE-SEAL.{n}": "L2" for n in range(1, 7)},
    "CE-SEAL.101": "L3", "CE-SEAL.102": "L3", "CE-SEAL.103": "L2",
    "RUBRIC.1": "L4", "REVIEW.1": "L5",
}


def api(endpoint, *fields):
    response = subprocess.run(["gh", "api", endpoint, *fields], check=True,
                              timeout=30, capture_output=True)
    return json.loads(response.stdout)


def pages(endpoint, key=None):
    for page in range(1, 1001):
        data = api(f"{endpoint}?per_page=100&page={page}")
        rows = data[key] if key else data
        if not isinstance(rows, list):
            raise ValueError("invalid page")
        yield from rows
        if len(rows) < 100:
            return
    raise ValueError("incomplete pagination")


def connection(number, field, selection, head):
    owner, name = os.environ["GITHUB_REPOSITORY"].split("/")
    query = """
    query($owner:String!, $name:String!, $number:Int!, $cursor:String) {
      repository(owner:$owner, name:$name) {
        pullRequest(number:$number) {
          headRefOid
          records: FIELD(first:100, after:$cursor) {
            nodes { SELECTION }
            pageInfo { hasNextPage endCursor }
          }
        }
      }
    }""".replace("FIELD", field).replace("SELECTION", selection)
    fields = ["-f", "query=" + query, "-f", "owner=" + owner, "-f", "name=" + name,
              "-F", f"number={number}"]
    cursor = None
    while True:
        data = api("graphql", *fields, *(["-f", "cursor=" + cursor] if cursor else []))
        pr = data["data"]["repository"]["pullRequest"]
        if data.get("errors") or pr["headRefOid"] != head:
            raise ValueError("stale or incomplete review data")
        yield from pr["records"]["nodes"]
        page = pr["records"]["pageInfo"]
        if page["hasNextPage"] is False:
            return
        if not page["endCursor"] or cursor == page["endCursor"]:
            raise ValueError("broken review pagination")
        cursor = page["endCursor"]


def required_corrections(number, head):
    required = set()
    for review in connection(number, "reviews", "databaseId state", head):
        if review["state"] == "CHANGES_REQUESTED":
            required.add(f"review:{review['databaseId']}")
    for event in connection(number, "timelineItems",
                            "__typename ... on ReviewDismissedEvent { previousReviewState review { databaseId } }",
                            head):
        if event["__typename"] == "ReviewDismissedEvent" and event["previousReviewState"] == "CHANGES_REQUESTED":
            required.add(f"review:{event['review']['databaseId']}")
    selection = "id path isResolved isOutdated comments(first:1){nodes{originalCommit{oid}}}"
    for thread in connection(number, "reviewThreads", selection, head):
        # Resolution alone has no Actions trigger. Catch a code change on the
        # commented path at synchronize, even before the reviewer clicks Resolve.
        changed = thread["isResolved"] or thread["isOutdated"]
        if not changed:
            original = thread["comments"]["nodes"][0]["originalCommit"]["oid"]
            if not re.fullmatch(r"[0-9a-f]{40}", original):
                raise ValueError("missing review revision")
            changed = bool(git("diff", "--name-only", original, head, "--", ":(literal)" + thread["path"]))
        if changed:
            required.add("thread:" + thread["id"])
    return required


def mappings(body):
    active = False
    fenced = False
    for line in body.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
        if fenced:
            continue
        if re.match(r"^#{1,6}\s", line):
            active = bool(re.fullmatch(r"#{1,6}\s+Corrections and layers\s*", line))
        elif active:
            match = re.fullmatch(r"- (review:\d+|thread:[A-Za-z0-9_-]+)\s*\|\s*"
                                 r"([A-Z0-9-]+\.\d+)\s*\|\s*(L[1-5])\s*", line)
            if match:
                item, control, layer = match.groups()
                if LAYERS.get(control) != layer:
                    raise ValueError("unknown control or mismatched layer")
                yield item


def current_pr(repo, number, head):
    pr = api(f"{repo}/pulls/{number}")
    if pr["head"]["sha"] != head:
        raise ValueError("stale pull request head")
    return pr


def corrections(result, repo, number, head):
    numbers = [number] if number else [
        pr["number"] for pr in pages(f"{repo}/commits/{head}/pulls")
        if pr["state"] == "open" and pr["base"]["ref"] == "main" and pr["head"]["sha"] == head
    ]
    result.bind("prs", numbers)
    for number in numbers:
        pr = current_pr(repo, number, head)
        required = required_corrections(number, head)
        listed = Counter(mappings(pr["body"] or ""))
        result.bind(str(number), [sorted(required), opaque(pr["body"] or "")])
        for item in sorted(required):
            if listed[item] != 1:
                result.reject(1, item)
            else:
                result.accept()


def presence(result, repo, number, head):
    run_id, attempt = int(os.environ["GITHUB_RUN_ID"]), int(os.environ["GITHUB_RUN_ATTEMPT"])
    endpoint = f"{repo}/actions/runs/{run_id}/attempts/{attempt}"
    run = api(endpoint)
    if run["head_sha"] != head or run["run_attempt"] != attempt or run["id"] != run_id:
        raise ValueError("stale workflow attempt")
    jobs = list(pages(endpoint + "/jobs", "jobs"))
    expected = ["gate/" + name for name in (*GATES, "pr-corrections")]
    for name in expected:
        matches = [j for j in jobs if j["name"] == name]
        result.bind(name, [(j["id"], j["head_sha"], j["conclusion"]) for j in matches])
        if len(matches) != 1:
            result.reject(1, name)
            continue
        job = matches[0]
        if (job["run_id"] != run_id or job["run_attempt"] != attempt or job["head_sha"] != head
                or job["status"] != "completed" or job["conclusion"] != "success"):
            result.reject(2, name)
        else:
            result.accept()
    if number:
        current_pr(repo, number, head)
    else:
        ref = quote(os.environ["GITHUB_REF_NAME"], safe="/")
        if api(f"{repo}/git/ref/heads/{ref}")["object"]["sha"] != head:
            raise ValueError("stale push")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("presence", "pr-corrections"))
    parser.add_argument("--pr", type=int, default=int(os.environ.get("PR_NUMBER") or 0))
    args = parser.parse_args()
    start = time.monotonic()
    result = Result(args.command)
    head = os.environ["GATE_HEAD"]
    result.bind("head", head)
    try:
        if git("rev-parse", "HEAD") != head:
            raise ValueError("checkout mismatch")
        if os.environ["GITHUB_EVENT_NAME"].startswith("pull_request") and not args.pr:
            raise ValueError("missing pull request")
        check = presence if args.command == "presence" else corrections
        check(result, "repos/" + os.environ["GITHUB_REPOSITORY"], args.pr, head)
    except subprocess.TimeoutExpired:
        result.reject(99, "timeout")
    except Exception:
        result.reject(0, "incomplete-or-stale-input")
    receipt = result.receipt()
    receipt.update(revision=head, duration_ms=round((time.monotonic() - start) * 1000))
    print(json.dumps(receipt, sort_keys=True))
    return int(bool(result.failed))


if __name__ == "__main__":
    raise SystemExit(main())
