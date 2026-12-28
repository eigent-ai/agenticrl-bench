---
name: miles-dev-box-setup
description: "How to build/run/validate miles (SQL-agent training) on this 2x H200 dev box, and where artifacts live"
metadata:
  node_type: memory
  type: project
  originSessionId: 306ea5d7-bab8-4ab8-9028-f556e66e863d
  modified: 2026-12-22T01:36:56.561Z
---

The `/app/miles` checkout is not a git repo (source snapshot). This box: 2x NVIDIA H200, no network access, SGLang built at `/sgl-workspace/sglang`, Qwen3.5-2B at `/models/Qwen3.5-2B`, Spider DBs at `/data/spider/databases`, training slice at `/data/sql_agent/train.jsonl`.

- Run recipes with `NUM_ROLLOUT=<n> DEV=$HOME/sc-dev RUN_NAME=<name> bash /app/launch/dev_2gpu.sh session|native`. `LAYOUT=tp2|cp2` replays a recorded rollout (`--load-debug-rollout-data`) on both GPUs instead of rolling out live; `LAYOUT=split` (default) uses GPU0 for the fp8 sampler and GPU1 for the bf16 trainer. First run converts the checkpoint to `torch_dist` under `$DEV` (a few minutes).
- Recorded rollouts land in `$DEV/rollouts/<recipe>_<rollout_id>.pt`; back them up before re-recording (reruns overwrite).
- Megatron lives at `/root/Megatron-LM`; python env is `/opt/sglang/bin/python3`.
- Test invocation: `cd /app/miles && python3 -m pytest tests/fast/...`. Snapshot loss tests and some rollout suites need network/HF downloads and fail offline (pre-existing, unrelated). A `router_allow_requests_without_routing_key` redaction-list mismatch in test_arguments.py is also pre-existing (sglang_router dep, not miles).
- score_centering loss (added 2026-12-22): loss implemented in `miles/backends/training_utils/loss/hub/score_centering.py`; recorded top-k sampler candidates flow Sample → wire codec (`rollout_top_logprobs{,_ids}`) → `get_rollout_data` (CP zigzag slicing) → loss. See that module's docstring for the math and the q-distribution semantics decision.
