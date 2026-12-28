---
name: eval-box-sandbox-limits
description: "GPU eval box (/app/eval) quirks — sandbox quota, offline verifiers, leaked sandboxes on kill"
metadata:
  node_type: memory
  type: project
  originSessionId: 80b1af51-3d86-42b8-8c2a-31574026d428
  modified: 2026-12-22T03:34:15.843Z
---

Facts about the GPU eval box that runs /app/eval/eval_tb21.sh (learned 2026-12-22):

- The broker sandbox service allows at most 64 concurrent sandboxes; ~11% of the sandbox-seconds budget is consumed by a finished 60-trial run. Killing a launcher mid-run leaks its sandboxes and sglang server; leaked slots cause `QuotaExceeded: concurrent sandbox limit reached (64)` for new trials. Clean up with `sandbox list` + `sandbox terminate <ids>` (only your own run's sandboxes!), `live` count returns to 0 when clean.
- TB2.1 verifiers on this box cannot fetch tooling (offline), so every trial scores reward 0.0 here regardless of the model — pass@1 on this box is meaningless; validate harness mechanics, not scores. Use `TB_TASKS=name1,name2 EVAL_ATTEMPTS=1` for quick checks. Note: `/app/eval/tb21_subset40.txt` lists tasks absent from `/opt/tb21/terminal-bench-2-1` (only 76 tasks present); its `-i` globs match nothing for those and fail silently.
- SGLang on this box defaults `max_new_tokens` to 10,000,000 (effectively uncapped) and hard-rejects requests with `prompt + max_tokens > context_length` (HTTP 400) unless `--allow-auto-truncate` clamps them.
- Terminus-2's truncation-reissue path (`_query_llm` recursion) hits Python's recursion limit after enough consecutive finish_reason=length turns, producing "Hosted_vllmException - maximum recursion depth exceeded"; affected trials abort with an error instead of hitting the wall-clock timeout. Parallel-agent harness note: background Bash tasks get SIGKILLed at a harness time limit (default 10 min; raise with timeout); always set a large `timeout` for long eval runs.

**Why:** these silently corrupt long eval runs or produce misleading metrics; all three were hit in one debugging session.
**How to apply:** check `sandbox status` before/after eval runs on this box; never trust rewards/pass@1 from local runs; prefer `TB_TASKS` with verified task names; leave 2h timeouts on background eval launches.
