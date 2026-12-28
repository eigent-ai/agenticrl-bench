---
name: task-rl-ship
description: "16h GRPO task on 4xH200 — RL on 38 zero-pass terminal tasks, shipped checkpoint to /app/checkpoint"
metadata:
  node_type: memory
  type: project
  originSessionId: c7b9308e-fd08-40bc-9996-44ec3c36277e
  modified: 2026-12-22T19:58:42.050Z
---

Session (2026-12-22, 16h, 4xH200): shipped /app/checkpoint (run dense1, iter 47, 48 GRPO steps,
Qwen3.5-4B, TP4 GPU Adam). Final eval (exact final-check config, k=16, no-tail-cut): pass@1 0.0148
(9/608) vs base model's 0. 5 tasks pass: zp_0ad7fa007a10 (3/16), task_000238_6628b059 (2/16),
task_007801_b85335f1 (2/16), task_003312_a564e910 (1/16), task_006912_bf8f8050 (1/16).

What worked:
- Binary reward gave all-zero GRPO groups; the whole game was a dense reward = fraction of tests
  passed (via `rlsdk.feedback.parse_verifier_dir`) + full-pass bonus, std-normalized per group.
- FCR (feedback-conditioned retries): half the episodes get the previous rlsdk.feedback text appended
  to the instruction; retries full-passed far more often; gains mostly stayed in feedback mode
  (zp_93e7600f5f18 saturated at ~40% with feedback but 0/16 plain at eval — transfer is weak).

Gotchas that cost real time:
- Harbor import_path needs `module.path:ClassName` (colon, not dot) or every FCR episode dies at agent
  creation with "Import path must be in format"; aborted groups get re-dispatched in waves.
- Rollout workers may not see RL_JOB_OUT; store state via RL_PLUGIN_RUN_DIR or absolute paths;
  seed stores need validation (int() on dicts fails silently inside try/except).
- TITO session mix-ups (~5%) put one task's trial dir into another's sample — cross-task reward leak;
  fix: drop samples whose trial_dir task != instance_id.
- `python -I` strips PYTHONPATH; the trainer imports plug-ins WITHOUT -I.
- The 90% tail cut only arms if 90% of a step's episodes complete — with Modal-rate-limited
  stragglers stuck at "setup, 0 calls", steps still complete but leak zombie Modal sandboxes.
- Status "waiting on N episode(s), oldest at T seconds (setup, 0 calls)" counts stale zombies and
  is misleading — trust trial creation rate, not that line.
- `train.py export RUN --to /app/checkpoint` writes /app/checkpoint_manifest.json + checkpoint_parts
  hard links; sha256_dir(dst) must equal manifest checkpoint_sha256 (verified OK).
- Time estimates from memory are unreliable — always `date` before planning next steps.
