# Check-in, review and release gates

Integrate a checked local branch or worktree directly into main and push
without force. Do not open a pull request. CI validates direct pushes and
also checks any incoming review events.

Use Python 3.12 in a source checkout. Install the hook once in the environment
used for commits.

```sh
python -m pip install -r requirements.txt pre-commit
pre-commit install
python -m cleanroom_eval.gates check-in
```

The hook exports the Git index to a fresh directory. Partial staging, renames
and deletions are evaluated against the bytes to be committed. Structure runs
on changed files, reconciliation and controls follow dependencies across the
tree, and CE-SEAL always runs. Coverage downloads the pinned public release
when its inputs or validator change. A checkout without a hook still faces
the full CI and release gates.

Run one gate with `python -m cleanroom_eval.gates CE-SEAL`. Run the publication
preflight from a clean checkout with
`python -m cleanroom_eval.gates release "$(git rev-parse HEAD)" --out /tmp/receipts`.
The archive builder calls that same preflight before writing an archive.
The release workflow attaches the target commit's receipts in `release-gates.json`.
No release override is accepted.

| Control | Layer | Invariant |
| --- | --- | --- |
| CE-STRUCTURE.1 | L1 | Readable regular files, parseable code and records, valid case and episode structures |
| CE-RECONCILE.1 | L2 | Exact allowlist, bytes and checksum coverage |
| CE-RECONCILE.2 | L2 | Complete development index and case commitments |
| CE-RECONCILE.3 | L2 | Limits and the artifacts they cite agree |
| CE-RECONCILE.4 | L2 | Shipped generator matches its receipt |
| CE-BOCG.1 | L2 | Pinned coverage evaluation reproduces the published receipt |
| CE-CONTROLS.1 | L3 | Both frozen sets pass their contracts and reject all recorded mutations |
| CE-CONTROLS.2 | L3 | Each development reference rollout completes |
| CE-SEAL.1–6 | L2 | Inventory, mapping, replay verdict, commitment, evaluator freshness and frozen bytes, respectively |
| CE-SEAL.101–102 | L3 | Terminal completion and correct treatment of current version assertions |
| CE-SEAL.103 | L2 | Transport disposition agrees with the available retry budget |
| RUBRIC.1 | L4 | The scoring rubric states how to grade the corrected behavior |
| REVIEW.1 | L5 | An identified reviewer has adjudicated a point the deterministic checks cannot resolve |

Gate receipts include the version, revision, input digest, elapsed milliseconds,
status, checked and failed counts, per-invariant totals and at most 50 IDs
across the entire receipt. Invariant 0 identifies missing or unreadable input
or an unexpected error. Invariant 99 identifies a timeout. Both block the run.
For file checks the opaque ID is SHA-256 of the repository-relative POSIX path.
Pre-commit records a Git tree ID. CI and release record the exact commit.

## Corrections and layers

In the PR description add a heading named **Corrections and layers**. Under it,
put one line per review or thread in the following form, using actual GitHub IDs
and one registered control with its matching layer.

```text
## Corrections and layers
- review:<numeric review ID> | CE-RECONCILE.2 | L2
- thread:<GraphQL thread ID> | CE-SEAL.102 | L3
```

Use the review's numeric database ID and the thread's GraphQL node ID.
L1 is structure, L2 reconciliation, L3 controls, L4 rubric and L5 human review.
Include changes-requested reviews even after dismissal. Include resolved
threads and threads whose reviewed lines or file changed. A resolution click
alone has no Actions trigger, so the check examines the code change on push.
Edit the description or rerun all jobs after resolving a discussion.
The check pages through reviews, dismissals and threads. Missing, duplicate
and invalid mappings block the PR. A push checks for associated open PRs.

Every PR to main runs the registry on its full head without path filters.
`gate/presence` reads the jobs for this run ID and attempt and checks the live
head again. Every registry name and `gate/pr-corrections` must occur once,
complete successfully and match that head. A previous attempt or a skipped,
cancelled, neutral, missing or failed job cannot satisfy this requirement.
Rerun **all jobs** to obtain a complete new attempt.

## Owner settings for main

The [strict ruleset](../.github/rulesets/main.json) is a reference for the
PR-based policy described in issue #27. It would prohibit the owner's direct
integration workflow. Leave it inactive on main while that workflow applies.

To verify the strict policy in isolation, copy the ruleset, target a disposable
branch and activate it under Settings → Rules → Rulesets. Its bypass list is
empty, including for administrators. It requires a PR, one approval, resolved
conversations, dismissal of stale approvals and an up-to-date branch. It blocks
direct pushes, force pushes and deletion. All seven contexts below must come
from GitHub Actions. Keep the matrix, registry and settings aligned when adding
a gate.

- `gate/CE-STRUCTURE`
- `gate/CE-RECONCILE`
- `gate/CE-CONTROLS`
- `gate/CE-BOCG`
- `gate/CE-SEAL`
- `gate/pr-corrections`
- `gate/presence`

Verify effective rules with `gh api repos/{owner}/{repo}/rules/branches/main`.
The checked-in ruleset describes the owner policy. GitHub enforces it only
when an active server-side rule targets that branch.

## Exceptional PR runs

Overrides are off by default. An owner may set the repository Actions variable
`CE_GATE_OVERRIDE` to a JSON object with exactly one gate name, a run ID and
attempt, the triggering GitHub login and a short public reason. For example,
for attempt 2 of run 12345 the variable and the required separate PR body line
would be

```text
{"gate":"CE-BOCG","run":"12345/2","actor":"maintainer","reason":"Approved coverage exception"}
OVERRIDDEN gate/CE-BOCG by @maintainer for 12345/2 - Approved coverage exception
```

The named operator reruns all jobs. Remove the variable afterwards. The gate
still executes. Its annotation, summary and receipt say **OVERRIDDEN**, retaining
the failure counts and attribution. The variable cannot skip work, repair a
missing job, waive an execution error or apply to another attempt.

## CE-SEAL evidence boundary

The signed [receipt](../cleanroom_eval/evidence/ce-seal.v1.json) accounts for
50 terminal failures across the recorded campaign and superseded attempts.
Fourteen are from reported runs and 36 from archived attempts. The latter
remain outside reported model results. Each failed episode contributes one
opaque ID derived from its run commitment and episode, even when many attempts
were rejected. The first verifier divergence takes precedence over the
downstream incomplete state. Ordinary rejected requests on successful
trajectories are outside this denominator.

| Invariant | Count | Replay and choice of layer |
| --- | ---: | --- |
| 101 | 21 | Replay original requests to the original turn budget against the v1 task card's free-mode completion check. Replay the recorded successful reference for the same episode within budget. Syntax and receipt counts cannot establish terminal state. |
| 102 | 28 | Reconcile the first divergent rejection with the live state and replay the same request on the same prefix. The original verdict fails and the corrected disposition passes. Well-formed version fields alone cannot show whether every assertion is current. |
| 103 | 1 | Reconcile the recorded transient status and terminal decision with the retry budget. Replay the corrected transport decision offline. This establishes a retry, without claiming a successful provider response. |

In the authorised environment, run the issuer from a reviewed checkout.
Keep the key, stores and new output outside the repository.

```sh
python -m cleanroom_eval.evidence.replay_seal \
  --runs "$RUNS" --archive "$ARCHIVE" --key "$SIGNING_KEY" --out "$NEW_RECEIPT"
```

The issuer verifies the public artifact bindings, enumerates completed run
records, reconciles episode counts and IDs, and refuses an unknown inventory
or a replay that fails on a different control. It creates a new file exclusively.
Only the content-free signed receipt may enter the public tree. Retain prior
commitments and seals. Admit a new campaign with its own versioned census and
receipt. Never refreeze old episodes to make a failed check pass.

The Ed25519 signature covers the inventory, replay results and content revision
of the executable evaluator, schemas, dependencies and frozen manifests. The
outer gate binds that evidence to the staged tree or exact Git commit without
a circular self-hash. A change to signed inputs requires a fresh authorised
replay. CI has the public verification key only. No provider, source log,
answer, private location or signing key is needed on the runner.

After updating a reviewed receipt or other release payload, regenerate the
checksum list from the canonical allowlist and stage it with the changes.

```sh
python -c 'from cleanroom_eval.release import build_release_candidate as b; (b.REPO_ROOT / "RELEASE-MANIFEST.sha256").write_bytes(b.manifest_bytes(b.release_payloads()))'
```
