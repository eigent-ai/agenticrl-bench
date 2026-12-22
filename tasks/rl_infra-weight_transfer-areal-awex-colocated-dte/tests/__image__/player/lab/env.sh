# Shared, offline execution environment; source this file in a fresh shell.
set -euo pipefail
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
BASE=/opt/dtelab
export BENCH_AREAL="$ROOT" BENCH_MODEL="$BASE/model" BENCH_DATA="$BASE/spider"
export SQL_AGENT_DB_ROOT="$BASE/spider/databases"
export OMP_NUM_THREADS=2 OPENBLAS_NUM_THREADS=1 TOKENIZERS_PARALLELISM=false
export PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
export PYTHONNOUSERSITE=1 AREAL_ALLOW_DEFAULT_ADMIN_KEY=1
export VIRTUAL_ENV="$BASE/venv"
unset CONDA_PREFIX PYTHONHOME
export WANDB_MODE=disabled
export CUDA_HOME="$BASE/cuda"
export TRITON_PTXAS_BLACKWELL_PATH="$CUDA_HOME/bin/ptxas"
export TRITON_PTXAS_PATH="$CUDA_HOME/bin/ptxas"
export PATH="$BASE/venv/bin:$PATH"
sp="$BASE/venv/lib/python3.12/site-packages"
export CUDNN_HOME="$sp/nvidia/cudnn" NVRTC_HOME="$sp/nvidia/cuda_nvrtc" CURAND_HOME="$sp/nvidia/curand"
export NVTE_CUDA_INCLUDE_DIR="$CUDA_HOME/include"
export CPATH="$CUDA_HOME/include:$sp/nvidia/curand/include" CUDA_PATH="$CUDA_HOME"
export CPLUS_INCLUDE_PATH="$CPATH" C_INCLUDE_PATH="$CPATH"
export PATH="$CUDA_HOME/bin:$PATH"
export LIBRARY_PATH="$CUDA_HOME/lib:$CUDA_HOME/lib/stubs:$sp/nvidia/curand/lib"
export FLASHINFER_EXTRA_LDFLAGS="-L$CUDA_HOME/lib -L$CUDA_HOME/lib/stubs"
export LD_LIBRARY_PATH="$sp/nvidia/cuda_runtime/lib:$CUDNN_HOME/lib:$NVRTC_HOME/lib:$CURAND_HOME/lib:$sp/nvidia/cublas/lib:$sp/nvidia/nvjitlink/lib:/usr/local/nvidia/lib64:/usr/local/cuda/lib64${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"

# Single-node offline lab. In the pinned Ray this flag selects loopback
# through get_node_ip_address() on Linux too.
export AREAL_LAB_LOCAL_ONLY=1 RAY_ENABLE_WINDOWS_OR_OSX_CLUSTER=0 RAY_USAGE_STATS_ENABLED=0
export GLOO_SOCKET_IFNAME=lo NCCL_SOCKET_IFNAME=lo
export AWEX_MASTER_ADDR=127.0.0.1 SGLANG_HOST_IP=127.0.0.1
export NO_PROXY='*' no_proxy='*'
unset HTTP_PROXY HTTPS_PROXY ALL_PROXY http_proxy https_proxy all_proxy

export PYTHONPATH="$ROOT:$ROOT/lab:$BENCH_DATA"
[[ -x "$VIRTUAL_ENV/bin/python" && -x "$CUDA_HOME/bin/ptxas" ]]
[[ -r "$BENCH_DATA/train.jsonl" && -r "$BENCH_MODEL/model.safetensors" ]]
cd -- "$ROOT"
