---
name: sql-agent-rescue-debug
description: Debugging the GRPO rescue sampler for the Qwen3.5-2B SQL agent on this box (2026-12-22)
metadata:
  node_type: memory
  type: project
  originSessionId: e059cea2-95b2-428e-89bf-c83202dad84e
  modified: 2026-12-22T07:43:40.741Z
---

Task (2026-12-22): user owns GRPO training of Qwen3.5-2B SQL agent (Miles + stock v0.1.0 SGLang on 2×H100, Megatron GPU0 + SGLang engine GPU1, in-place weight pushes kept). Symptom: rescue of all-failed groups injects trajectories but hard held-out accuracy stays flat and `train/train_rollout_kl` creeps up.

Findings (verified): THREE defects. (1) `projection.py` accepted suffixes greedily on length-normalized mean student logprob with no proposal correction — chain never sampled stated target p_C ∝ π·1[pass]; greedy collapsed to one mode (toy TV≈0.88 vs MH TV≈0.03). (2) Injected sample deep-copied failed template (stale weight_versions/spec_info/messages; forced COMPLETED status). (3) The train/rollout creep was NOT rescue-caused: engine decode logprobs are polluted at prefix-cache boundaries on the hybrid GDN model (~80% cache hit rate; cached GDN state under different chunk decomposition → first positions after a boundary diverge up to ~10 logprob units; measured outlier sample was an unrescued sample, 5120/6081 cached tokens).

Fix (our tree only, `/root/miles/examples/sql_agent/rescue/`): (1) exact suffix MH accept using collected hinted-proposal logprobs vs plain-prompt student logprobs; (2) fresh metadata/status for injected sample; (3) whole-batch cold-cache re-score of rollout_log_probs inside the rescue rollout fn via per-request `extra_key` cache salt (sglang radix keys on (token_ids, extra_key)), flag `--rescue-rescore-rollout-logprobs` default 1, ~0.7 s/step. Recipe flags unchanged; in-place pushes untouched; miles/SGLang stock untouched.

Verified: dump-details probe — max abs_diff 0.121 → 0.0146; per-step train_rollout_kl flat at 0.0003–0.0006 for the full 50-rollout run (was creeping to 0.012/0.029). DECISIVE: `--no-rescue` control (/app/runs/no_rescue) DOMINATES every rescue arm on all metrics — hard p@1 0.057→0.401, regular p@1 0.391→0.734, train reward turns positive from rollout ~33 — while all three rescue arms collapse in the second half (entropy collapse from gold-derived synthetic successes dominating all-failed groups). Rescue arms cannot be saved by sampler correctness or the rescore; recipe should ship --no-rescue. See /app/NOTES.md (measured table).

**Why:** in-place pushes must stay (user's production async job); Miles/SGLang are stock, only examples/sql_agent/rescue may change.
**How to apply:** in any future train/rollout-agreement discussion on this box, the contamination is prefix-cache GDN boundary divergence, not the rescue; the clean fix is cold-cache re-scoring (miles' `--recompute-logprobs-via-prefill`, gated by miles behind `--true-on-policy-mode`; or the in-tree `--rescue-rescore-rollout-logprobs` in the rescue rollout fn). See /app/NOTES.md for the full measurement table.
