"""Maintenance smoke: real separated AReaL adapter code on CPU/Gloo.

Use the pinned dependency environment with CUDA_VISIBLE_DEVICES empty.
This does not exercise the colocated candidate and is not a grading signal.
"""

from datetime import timedelta
import importlib.util
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
from unittest.mock import patch

import torch
import torch.distributed as dist

from areal.engine.awex.adapters import megatron_adapter, sglang_adapter
from awex.transfer.transfer_plan import CommunicationOperation
from dte import DeltaEngine
from dte.backends.awex_backend import AwexTransport
from dte.core import delta_p2p, separation


def operation(key, dtype):
    src = NS(name=key, shape=(5, 8), dtype=dtype)
    dst = NS(name=key, shape=(5, 5), dtype=dtype)
    return CommunicationOperation(
        1,
        src,
        (0, 2),
        0,
        dst,
        (0, 0),
        (5, 5),
        (slice(0, 5), slice(2, 7)),
        (slice(0, 5), slice(0, 5)),
    )


def schedule(rank, world, sends, recvs, group, name, step):
    assert world == 2
    assert not (sends if rank == 0 else recvs)
    ops = [
        op
        for peers in (sends, recvs)
        for group_ops in peers.values()
        for _, op in group_ops
    ]
    if ops:
        for work in dist.batch_isend_irecv(ops):
            work.wait()


def check_scope():
    """Neither separated variant should be a drop-in shared-device service."""
    peer = {1: [operation("x", torch.bfloat16)]}
    for coalesce in ("0", "1"):
        with patch.dict(os.environ, DTE_DELTA_P2P_COALESCE=coalesce):
            for send, recv, mapping, message in (
                (peer, peer, {}, "single direction"),
                (peer, {}, {1: 0}, "native process group ranks"),
                ({0: peer[1]}, {}, {}, "own rank"),
                ({}, {0: peer[1]}, {}, "own rank"),
            ):
                try:
                    separation.two_round_delta_exchange(
                        transfer_rank=0,
                        world_size=2,
                        send_plan=NS(operations=send),
                        recv_plan=NS(operations=recv),
                        train_to_infer_device_mapping=mapping,
                        weights_update_group=None,
                        send_payloads_by_op={},
                        recv_params={},
                        value_dtype=torch.bfloat16,
                        device=torch.device("cpu"),
                        schedule_fn=None,
                        slice_fn=None,
                    )
                except ValueError as exc:
                    assert message in str(exc), exc
                else:
                    raise AssertionError("unexpected separated route")


def main(rank, addr):
    dist.init_process_group(
        "gloo", rank=rank, world_size=2, init_method=addr, timeout=timedelta(seconds=40)
    )
    try:
        ops = [operation("x", torch.bfloat16), operation("y", torch.float32)]
        state = NS(
            _transfer_rank=rank,
            _world_size=2,
            _transfer_plan=NS(operations={1 - rank: ops}),
            _weights_update_group=dist.group.WORLD,
            _separation_wire_dtypes=[torch.bfloat16, torch.float32],
            _separation_delta_transport=NS(
                execute_recursive_partition_stream_transfer=schedule
            ),
        )
        adapter = megatron_adapter if rank else sglang_adapter
        cpu = NS(
            device=lambda _: torch.device("cpu"), cuda=NS(current_device=lambda: 0)
        )
        with patch.object(adapter, "torch", cpu):
            for version, (mode, empty) in enumerate(
                [("1", False), ("1", True), ("0", False), ("0", True)], 1
            ):
                os.environ["DTE_DELTA_P2P_COALESCE"] = mode
                params, masks, target, expect = {}, {}, {}, {}
                for op in ops:
                    key = op.send_shard_meta.name
                    dtype = op.send_shard_meta.dtype
                    a = torch.arange(40, dtype=dtype).reshape(5, 8)
                    keep = (a % 3 == 1) & (not empty)
                    params[key], masks[key] = a, keep
                    target[key] = torch.full((5, 5), -1, dtype=dtype).T
                    expect[key] = torch.where(keep, a, -1)[:, 2:7]
                if rank:
                    megatron_adapter.AwexMegatronAdapter._execute_separation_delta_send(
                        state, params, masks, version
                    )
                else:
                    sglang_adapter.AwexSGLangAdapter._execute_separation_delta_recv(
                        state, target, version
                    )
                    for k in expect:
                        torch.testing.assert_close(target[k], expect[k], rtol=0, atol=0)
                dist.barrier()
    finally:
        dist.destroy_process_group()


if __name__ == "__main__":
    if __debug__ is False or torch.cuda.is_available():
        raise RuntimeError("requires assertions and hidden CUDA devices")
    assert importlib.util.find_spec("dte.core.colocate_protocol") is None
    assert not hasattr(AwexTransport, "colocate_apply")
    assert not hasattr(DeltaEngine, "decode_for_live_apply")
    assert not hasattr(delta_p2p, "build_send_payloads_by_op_from_delta")
    check_scope()
    print("Rejected 8/8 unsupported routes before communication")
    with tempfile.TemporaryDirectory() as folder:
        torch.multiprocessing.start_processes(
            main,
            args=((Path(folder) / "gloo").as_uri(),),
            nprocs=2,
            start_method="fork",
        )
    print("Separated adapter smoke: 4/4 (two wire variants, nonempty and empty)")
