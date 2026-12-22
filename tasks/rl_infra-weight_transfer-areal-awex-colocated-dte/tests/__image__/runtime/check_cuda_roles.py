"""Build-time check of worker re-exec using the real starter and no GPU."""

import ctypes
import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path


def main(archive):
    for major in (12, 13):
        ctypes.CDLL(f"libcudart.so.{major}")

    with tempfile.TemporaryDirectory() as tmp:
        with zipfile.ZipFile(archive) as z:
            z.extractall(tmp)
        root = Path(tmp) / "awex-player"
        env = os.environ.copy()
        env["CUDA_VISIBLE_DEVICES"] = ""
        env["BENCH_AREAL"] = str(root)
        env["PYTHONPATH"] = os.pathsep.join(
            [str(root), str(root / "lab"), env["BENCH_DATA"]]
        )
        check = subprocess.run(
            [sys.executable, "-m", "areal.v2.training_service.worker", "--help"],
            cwd=root,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            check=True,
            timeout=300,
        )
        if (
            check.stdout.count("DTE_ACTOR_CUDA runtime=12 cuda13=hidden") != 1
            or "AReaL Train Worker" not in check.stdout
        ):
            raise RuntimeError("Worker entrypoint did not isolate its CUDA runtime")
        print("CUDA visibility: trainer cu12 only; parent cu12 + cu13")


if __name__ == "__main__":
    main(sys.argv[1])
