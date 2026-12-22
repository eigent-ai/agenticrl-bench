"""Keep cuDNN's CUDA runtime discovery local to Megatron's cu12 worker.

The image also supplies CUDA 13 for the SM103 SGLang kernel. The cuDNN
frontend bundled in TE probes both sonames and rejects two matches. Changing
LD_LIBRARY_PATH after Python has started cannot change glibc's search path.
Re-exec just the training entrypoint, before importing torch. Do not change
the guard, controller, inference server, or their subprocess environments.
"""

import os
import sys


def _start_actor():
    marker = "_DTELAB_CUDA_WORKER_PID"
    if os.environ.pop(marker, None) != str(os.getpid()):
        loader = "/lib64/ld-linux-x86-64.so.2"
        paths = os.environ.get("LD_LIBRARY_PATH", "").split(os.pathsep)
        keep = [
            d
            for d in paths
            if d and not os.path.isfile(os.path.join(d, "libcudart.so.13"))
        ]
        env = os.environ.copy()
        env[marker] = str(os.getpid())
        env["LD_LIBRARY_PATH"] = os.pathsep.join(keep)
        # Some CUDA images also register the toolkit in /etc/ld.so.cache.
        argv = [loader, "--inhibit-cache", sys.executable, *sys.orig_argv[1:]]
        os.execve(loader, argv, env)

    import ctypes

    ctypes.CDLL("libcudart.so.12")
    try:
        ctypes.CDLL("libcudart.so.13")
    except OSError:
        print("DTE_ACTOR_CUDA runtime=12 cuda13=hidden", flush=True)
    else:
        raise RuntimeError("CUDA 13 is still visible to the cu12 training worker")


if sys.orig_argv[1:3] == ["-m", "areal.v2.training_service.worker"]:
    try:
        _start_actor()
    except Exception as exc:
        # The site module would otherwise swallow startup errors.
        raise SystemExit(f"Could not isolate trainer CUDA runtime: {exc}") from exc
