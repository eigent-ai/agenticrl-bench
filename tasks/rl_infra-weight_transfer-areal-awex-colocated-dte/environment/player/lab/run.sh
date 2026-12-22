#!/usr/bin/env bash
# Use through bash bench; the offline verifier supplies its own output directory. 'config' needs no GPUs.
set -euo pipefail
source "$(dirname -- "$0")/env.sh"
case "${1:-}" in
  A) actor=d2p1t1; rollout=d1t2p1 ;;
  B) actor=d1p1t2; rollout=d2t1p1 ;;
  C) actor=d1p1t2; rollout=d1t2p1 ;;
  D) actor=d2p1t1; rollout=d2t1p1 ;;
  E) actor=d1p2t1; rollout=d1t2p1 ;;
  F) actor=d1p1t1c2; rollout=d2t1p1 ;;
  G) actor=d1p1t2; rollout=d1t1p2 ;;
  H) actor=d1p1t1c2; rollout=d1t2p1 ;;
  *) echo 'usage: bash lab/run.sh {A|B|C|D|E|F|G|H} config|RUN_ID' >&2; exit 2 ;;
esac
[[ ( $# == 2 || $# == 3 ) && $2 =~ ^[a-zA-Z0-9_-]{1,80}$ ]]
[[ -z ${3:-} || $3 == -full ]]
args=()
if [[ $2 == config ]]; then
  export TRIAL_ID="check-$1"
  BENCH_RUN_ROOT=$(mktemp -d /tmp/reshard-config.XXXXXXXX)
  args=(--check-config)
else
  export TRIAL_ID="$2"
  BENCH_RUN_ROOT="${DTE_LAB_RUN:?missing run root}"
  [[ -f "$BENCH_RUN_ROOT/request.json" ]]
  mkdir -- "$BENCH_RUN_ROOT/started"
  LD_PRELOAD="$sp/torch_memory_saver_hook_mode_preload.abi3.so" python -c 'import ctypes; ctypes.CDLL("libcudart.so.12"); print("TMS preload OK")'
  python -c 'import torch; print([torch.cuda.get_device_name(i) for i in range(torch.cuda.device_count())]); assert torch.cuda.device_count()==2 and torch.cuda.is_bf16_supported()'
fi
export BENCH_RUN_ROOT
if [[ ${3:-} == -full ]]; then args+=(--full-only); fi

export FLASHINFER_WORKSPACE_BASE="$BENCH_RUN_ROOT/flashinfer" HF_HOME="$BENCH_RUN_ROOT/hf-cache"
TRITON_CACHE_DIR=$(mktemp -d /tmp/reshard-triton.XXXXXXXX)
export TRITON_CACHE_DIR TRITON_CACHE_PATH="$TRITON_CACHE_DIR"
exec python -B "$ROOT/lab/train.py" "${args[@]}" --config "$ROOT/lab/spider.yaml" \
  "actor.backend=megatron:$actor" "rollout.backend=sglang:$rollout"
