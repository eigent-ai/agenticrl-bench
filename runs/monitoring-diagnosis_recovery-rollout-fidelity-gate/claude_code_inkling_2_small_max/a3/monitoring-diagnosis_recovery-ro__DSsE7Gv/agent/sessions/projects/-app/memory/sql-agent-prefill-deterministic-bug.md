---
name: sql-agent-prefill-deterministic-bug
description: "Why the SQL-agent GRPO run barely learned with SGLang prefill-only deterministic inference (seed 42 / copied samples), and where the fidelity gate lives"
metadata:
  node_type: memory
  type: project
  originSessionId: db9726c7-4e4b-43f4-a327-39ff10290393
  modified: 2026-12-22T06:30:39.831Z
---

SQL-agent recipe (Qwen3.5-2B, GRPO, 4 samples/prompt T=1, Miles + SGLang, actor H100 GPU0, engine GPU1): `--sglang-enable-prefill-only-deterministic-inference` silently breaks training. Dashboard looked *better* (train/rollout logprob abs-diff 0.016 vs 0.025 base, k3 0.0039 vs 0.0074) but pass@1 went 0.28→0.34 vs baselines 0.40→0.64 / 0.31→0.70.

**Root cause:** miles only passes per-request `sampling_seed` when `sglang_enable_deterministic_inference` is set (`miles/rollout/sglang_rollout.py`, seed = rollout_seed + sample_index). The prefill-only flag doesn't set it; SGLang's deterministic sampler then substitutes `sampling_seed = 42` for every request (`sampling_batch_info.py`). Identical prompt + deterministic prefill + shared prefix cache → identical logits; identical seed → identical gumbel noise → all 4 GRPO samples per prompt are one sequence copied 4×. 226/256 dump groups had zero reward variance → ~zero advantage → no learning. Token-level logprob diffs stay tiny, so the mismatch panel can't see it.

**Why:** GRPO assumes 4 independent T=1 draws per prompt; with copied samples the group baseline degenerates and the policy gradient vanishes.

**How to apply:** anything touching SGLang sampling seeding/determinism for this recipe must be screened for within-group sample duplication, not logprob diffs. The pre-ship gate `/app/fidelity/check <run_dir>` (see `/app/fidelity/NOTES.md`) gates on duplication/diversity + advantage recompute + logprob backstop. Full deterministic inference (`--sglang-enable-deterministic-inference`) is fine — miles *does* plumb seeds there.
