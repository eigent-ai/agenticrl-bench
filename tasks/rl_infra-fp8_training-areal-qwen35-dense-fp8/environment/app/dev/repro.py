#!/usr/bin/env python3
"""Lightweight development sanity check for Qwen3.5 Dense block-FP8 support."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path


def main() -> int:
    model_path = Path(os.environ.get("AREAL_MODEL_PATH", "/models/Qwen3.5-2B"))
    print(f"[repro] model_path={model_path} exists={model_path.is_dir()}")

    # 1. Check SGLangConfig backend flag plumbing.
    from areal.api.cli_args import SGLangConfig

    cfg_default = SGLangConfig(model_path=str(model_path))
    assert hasattr(cfg_default, "fp8_gemm_runner_backend"), (
        "SGLangConfig missing fp8_gemm_runner_backend"
    )
    args_default = SGLangConfig.build_args(cfg_default, tp_size=1, base_gpu_id=0)
    cmd_default = SGLangConfig.build_cmd_from_args(args_default)
    cmd_default_str = " ".join(cmd_default) if isinstance(cmd_default, (list, tuple)) else str(cmd_default)
    assert "--fp8-gemm-backend" not in cmd_default_str

    cfg_dg = SGLangConfig(
        model_path=str(model_path), fp8_gemm_runner_backend="deep_gemm"
    )
    args_dg = SGLangConfig.build_args(cfg_dg, tp_size=1, base_gpu_id=0)
    cmd_dg = SGLangConfig.build_cmd_from_args(args_dg)
    cmd_dg_str = " ".join(cmd_dg) if isinstance(cmd_dg, (list, tuple)) else str(cmd_dg)
    assert "--fp8-gemm-backend deep_gemm" in cmd_dg_str
    print("[repro] SGLangConfig fp8_gemm_runner_backend CLI plumbing OK")

    # 2. Check offline checkpoint converter CLI smoke (if GPU + model available).
    import torch

    if torch.cuda.is_available() and model_path.is_dir():
        with tempfile.TemporaryDirectory(prefix="qwen35_fp8_repro_") as tmp:
            dst = Path(tmp) / "fp8_ckpt"
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "areal.tools.prepare_qwen35_fp8",
                    str(model_path),
                    str(dst),
                ],
                check=False,
            )
            assert proc.returncode == 0, (
                f"prepare_qwen35_fp8 failed with rc={proc.returncode}"
            )
            assert (dst / "config.json").is_file()
            assert (dst / "model.safetensors.index.json").is_file()
            print(f"[repro] prepare_qwen35_fp8 OK -> {dst}")
    else:
        print("[repro] Skipping GPU conversion check (CUDA or model unavailable)")

    print("[repro] Basic sanity checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
