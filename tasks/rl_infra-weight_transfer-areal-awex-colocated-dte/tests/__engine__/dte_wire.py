"""Measure the CUDA IPC buffers and actual torch P2P submissions, not application logs."""

import functools
import inspect
import threading
from contextlib import ExitStack, contextmanager
from unittest.mock import patch

H = "__awex_delta_header__"
IDX = "@delta_idx"
VAL = "@delta_val"


def nbytes(tensor):
    return tensor.numel() * tensor.element_size()


def summarize(payload):
    """Keep no references to device tensors or storage after this call."""
    import torch

    info = {
        "logical_bytes": sum(nbytes(t) for t in payload.values()),
        "entries": len(payload),
        "idx_bytes": 0,
        "val_bytes": 0,
        "dense_bytes": 0,
        "costs": {},
    }
    if H not in payload:
        if any(k.endswith((IDX, VAL)) for k in payload):
            raise RuntimeError("index without header")
        if any(t.dtype != torch.bfloat16 for t in payload.values()):
            raise RuntimeError("non-BF16 anchor")
        info["costs"] = {k: [0, 0, nbytes(t)] for k, t in payload.items()}
        info.update(header=None, dense_bytes=info["logical_bytes"])
        return info
    header = payload[H]
    if header.dtype != torch.int64 or tuple(header.shape) != (6,):
        raise RuntimeError("bad header shape")
    info["header"] = header.tolist()
    idx = {k[: -len(IDX)] for k in payload if k.endswith(IDX)}
    vals = {k[: -len(VAL)] for k in payload if k.endswith(VAL)}
    dense = {k for k in payload if k != H and not k.endswith((IDX, VAL))}
    if idx != vals or idx & dense or info["header"][4:] != [len(idx), len(dense)]:
        raise RuntimeError("ambiguous IPC names")
    for key in idx:
        i, x = payload[key + IDX], payload[key + VAL]
        if (
            i.dtype not in (torch.int32, torch.int64)
            or x.dtype != torch.bfloat16
            or i.ndim != 1
            or i.shape != x.shape
        ):
            raise RuntimeError("invalid payload")
        info["costs"][key] = [nbytes(i), nbytes(x), 0]
        info["idx_bytes"] += nbytes(i)
        info["val_bytes"] += nbytes(x)
    if any(payload[k].dtype != torch.bfloat16 for k in dense):
        raise RuntimeError("invalid dense weight type")
    info["costs"].update({k: [0, 0, nbytes(payload[k])] for k in dense})
    info["dense_bytes"] = sum(nbytes(payload[k]) for k in dense)
    return info


@contextmanager
def capture():
    import torch
    import torch.distributed as dist
    from torch.distributed import distributed_c10d as c10d
    from awex.reader import nccl_reader
    from awex.util import tensor_util

    out = dict(ipc=[], buffers=[], sent=0, received=0, traffic={})
    deserialize = tensor_util.cuda_ipc_deserialize
    reconstruct = nccl_reader.reconstruct_ipc_weights
    lock = threading.RLock()
    nesting = threading.local()

    @functools.wraps(deserialize)
    def opened(*args, **kw):
        groups, metadata, names = deserialize(*args, **kw)
        if (
            len(names) != len(set(names))
            or not groups
            or not all(
                t.is_cuda and t.device.index == torch.cuda.current_device()
                for t in groups
            )
        ):
            raise RuntimeError("bad IPC buffers")
        out["buffers"].append(sum(nbytes(t) for t in groups))
        return groups, metadata, names

    @functools.wraps(reconstruct)
    def loaded(*args, **kw):
        value, n = reconstruct(*args, **kw)
        if not all(t.is_cuda for t in value.values()):
            raise RuntimeError("IPC must be on CUDA")
        out["ipc"].append(summarize(value))
        return value, n

    def p2p(original, kind):
        sig = inspect.signature(original)

        @functools.wraps(original)
        def account(*args, **kwargs):
            if not out["ipc"] or getattr(nesting, "ignore", False):
                return original(*args, **kwargs)
            binding = sig.bind(*args, **kwargs)
            tensor = binding.arguments["tensor"]
            group = binding.arguments.get("group")
            if tensor.is_cuda:
                if str(dist.get_backend(group)).lower() != "nccl":
                    raise RuntimeError("unexpected GPU transport")
                with lock:
                    size = nbytes(tensor)
                    out[kind] += size
                    key = f"{kind}:{tensor.dtype}"
                    out["traffic"][key] = out["traffic"].get(key, 0) + size
            nesting.ignore = True
            try:
                return original(*args, **kwargs)
            finally:
                nesting.ignore = False

        return account

    with ExitStack() as patches:
        patches.enter_context(patch.object(tensor_util, "cuda_ipc_deserialize", opened))
        patches.enter_context(
            patch.object(nccl_reader, "reconstruct_ipc_weights", loaded)
        )
        # torch's P2POp checks callable identity against distributed_c10d.
        # batch_isend_irecv calls op.op for each entry. Count at that level only.
        for name in ("isend", "irecv", "send", "recv"):
            fn = p2p(
                getattr(dist, name), "sent" if name.endswith("send") else "received"
            )
            for module in (c10d, dist):
                patches.enter_context(patch.object(module, name, fn))
        yield out
