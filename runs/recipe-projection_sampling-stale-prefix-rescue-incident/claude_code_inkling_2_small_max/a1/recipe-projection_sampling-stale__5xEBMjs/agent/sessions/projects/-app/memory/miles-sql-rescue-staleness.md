---
name: miles-sql-rescue-staleness
description: Key finding — in-place weight pushes in miles/SGLang never invalidate the radix/GDN cache; rescue rollout must flush per step
metadata:
  node_type: memory
  type: project
  originSessionId: 65a318e4-4ec4-4a50-8c68-7737250142cc
  modified: 2026-12-21T20:01:51.320Z
---

Working on the Qwen3.5-2B SQL-agent GRPO rescue (`/root/miles/examples/sql_agent/rescue/`), launched via `/app/launch/run_sql_rl.py` on 2 GPUs (Megatron GPU 0, SGLang engine GPU 1).

Key fact (Dec 2026): with `--pause-generation-mode in_place`, miles never flushes SGLang's caches on weight push. The hybrid GDN model runs a unified radix cache (`components (FULL, MAMBA)`); entries (KV + mamba/GDN state, hit rate ~0.8) persist across weight updates, so every request after a push attends to stale prefixes. The trainer recomputes log-probs fresh, so train/rollout agreement creeps upward over steps. Fix (in our tree): `RescueRolloutFn._call_train` flushes each engine's `/flush_cache` once per rollout step (engine idle then). After the fix, `train/train_rollout_kl` stayed flat (~0.0006–0.0026) vs doubling in one step before.

Related: in-place push works fine mechanically (7 buckets pushed, HTTP 200, engine==trainer weights); the prefill-vs-decode logprob gap is ~0.008 nats mean (numerics floor); eval pass@1 varies ±0.05 run-to-run at this eval size, so hard-set deltas <5 points are noise. miles flushes cache itself only in non-in_place modes and in `recompute_logprobs_via_prefill` (true-on-policy path) — the rescue initially replicated the prefill scoring but dropped that flush.
