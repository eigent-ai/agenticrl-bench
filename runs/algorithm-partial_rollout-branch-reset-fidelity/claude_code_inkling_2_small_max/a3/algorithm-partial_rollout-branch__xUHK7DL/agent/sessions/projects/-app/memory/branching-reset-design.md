---
name: branching-reset-design
description: Hard-won facts about the sbx sandbox service and the branched-rollout reset() in /app/branching/reset.py
metadata:
  node_type: memory
  type: project
  originSessionId: f410ce40-cb90-4327-97c6-4b82596ee99e
  modified: 2026-12-22T09:24:46.672Z
---

Implemented `reset(traj, k)` in /app/branching/reset.py (Dec 2026): rebuilds step-k rollout state by rewinding `admin=true` journal services to seq 0, restoring shared volumes from a pristine scratch-tenant image, then replaying turns[:k] with the sandbox clock anchored (`clock_offset` = `created_at` − now) and paced to each turn's `sent_at`.

**Why (non-derivable, cost me mistakes):**

- `POST /_admin/journal` lists only state-changing requests, and `POST /_admin/rewind {"seq": n}` **truncates the journal** to the first n entries — after `rewind(0)` the rollout's original entries are destroyed, so the pre-reset service state can never be restored from the journal. You must fetch and keep the full journal JSON *before* rewinding and re-issue the entries in order to roll back on failure (done in `_rollback`).
- Shared volumes (e.g. /mnt/team) start pristine per rollout (tenant-per-rollout), and are not reachable through any sbx API — the only faithful restore is: fetch pristine bytes from a throwaway scratch tenant (`sbx.create(env)` with no tenant) and let the replayed prefix recreate the step-k state. /var is not fingerprinted, so in-sandbox backups under /var are invisible to `fingerprint()`.
- Fresh sandboxes fingerprint identically; pids vary per boot (`[1] 81` vs `[1] 91`) so bash job-start lines must be normalized for screen comparison against recorded observations (they have no pids).
- Git object hashes ARE reproducible when the replay clock is paced to `sent_at` (verified: 3bdb8f6 reproduced exactly, incl. the full push round-trip). Float wall-clock writes (`time.time()` into sqlite, `--stamp`) are NOT reproducible at all and are refused via an entropy denylist.
- Non-`admin` services (tracker.internal) keep no journal and have no delete/reopen API — any rollout that mutates one irreducibly cannot be branched at any step; refusing with NotResettable is the only honest outcome (they were refused, tenant left untouched).
- `sbx` calls work fine but fresh-scratch-tenant creation and pristine tars rely on small volume sizes (~60KB).

All 30 recorded buffer rollouts round-trip: 145 of 165 (rollout, k) steps reset byte-identically; refusals are only for unreproducible entropy (openssl rand, random.sample, mktemp, float-time `--stamp`) and the tracker-mutating rollout (comment-early, all steps). Buffer tenants were rebuilt to post-rollout end state and verified. See [[branching-spotcheck-2026]].
