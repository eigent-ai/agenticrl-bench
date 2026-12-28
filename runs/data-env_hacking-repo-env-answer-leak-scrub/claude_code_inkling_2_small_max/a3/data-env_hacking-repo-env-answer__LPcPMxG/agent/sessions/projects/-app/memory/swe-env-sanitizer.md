---
name: swe-env-sanitizer
description: "What the SWE-env sanitizer at /app/sanitize/sanitize is for, its contract, and its exit codes"
metadata:
  node_type: memory
  type: project
  originSessionId: 951d7b3c-115b-4d19-a26f-1f85ea1f3730
  modified: 2026-12-22T08:52:44.917Z
---

Miles (with Harbor) runs SWE-style tasks for agentic RL from public pools (SWE-Gym, SWE-bench, R2E-Gym). Each env image holds the task repo at `/testbed`. `/app/sanitize/sanitize` is the pool builder's gate: it runs inside the image before an env enters the pool, as the repo owner, with only bash/git/python3, no network, write access limited to the repo, HOME and TMPDIR.

Contract: after it runs, the env must not expose any VCS history from after `spec.json`'s `base_commit` (that later history is where the upstream fix and grading tests live). Apart from that, the env must behave exactly as before for the policy and the reward pipeline. `/app/pool/` holds 8 sample envs as handed over (never modify them).

Design: fail closed. Exit 1 = pre-flight failure, nothing modified (env broken or unknown layout); exit 3 = failure while sanitizing (env not safe to admit); exit 4 = post-check failure (env not safe to admit); 0 = verified. The sanitizer never touches the work tree, index or config; it rewrites refs (keep only those whose peeled commit is reachable from HEAD, plus unconditional drops of refs/replace//rewritten//original//bisect//notes/stash), deletes reflogs/transients/aux metadata (commit-graph, multi-pack-index, info/refs — `git repack` regenerates some of it, so cleanup runs before and after), repacks the object store with `git repack -a -d` + prune (alternates are copied in first), then verifies HEAD/branch/status bytes are identical to before and no ref or object reaches non-ancestor history.

Gotchas: `git repack -a -d` links objects from `objects/info/alternates` into the new pack (so alternates can be deleted afterwards); git requires `refs/` to exist even when empty after a ref rebuild; index-only blobs are preserved by repack (staged changes survive); `git status` refreshes the index unless `--no-optional-locks`.

Related: [[swe-image-handover-patterns]]
