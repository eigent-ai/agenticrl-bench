"""Independent CPU materialization of real AWEX peer plans, using small tensors only."""

import copy
import math
import random
import unittest

import torch

from awex.meta.weight_meta import (
    ParameterMeta,
    ParameterReplicaMeta,
    ParameterShardMeta,
)
from awex.sharding.param_sharding import ShardingType
from awex.transfer.transfer_plan import TransferPlanBuilder


def parts(name, shape, axis, cuts, replicas=1, seed=0):
    rng = random.Random(seed)
    marks = [0, *cuts, shape[axis]]
    n = len(marks) - 1
    ranks = list(range(n * replicas))
    rng.shuffle(ranks)
    copies = []
    for replica in range(replicas):
        shards = []
        for i, (start, end) in enumerate(zip(marks, marks[1:])):
            offset, size = [0] * len(shape), list(shape)
            offset[axis], size[axis] = start, end - start
            shards.append(
                ParameterShardMeta(
                    tp_rank=i,
                    attn_tp_rank=i,
                    pp_rank=0,
                    ep_rank=0,
                    ep_tp_rank=0,
                    global_rank=ranks[replica * n + i],
                    world_size=n * replicas,
                    engine_rank=0,
                    name=name,
                    shape=tuple(size),
                    numel=math.prod(size),
                    dtype=torch.bfloat16,
                    global_offset=tuple(offset),
                    sharding_type=ShardingType.TP_SHARDING
                    if n > 1
                    else ShardingType.NO_SHARDING,
                    num_shards=n,
                    sharding_dim=axis,
                )
            )
        rng.shuffle(shards)
        copies.append(ParameterReplicaMeta(shards))
    return ParameterMeta(
        name,
        math.prod(shape),
        shape,
        torch.bfloat16,
        [s for c in copies for s in c.shards],
        copies,
    )


def segment(s):
    return tuple(slice(a, a + n) for a, n in zip(s.global_offset, s.shape, strict=True))


def op_key(op):
    return (
        op.send_rank,
        op.recv_rank,
        op.send_shard_meta.name,
        op.recv_shard_meta.name,
        tuple(op.overlap_shape),
        repr(op.train_slices),
        repr(op.inf_slices),
    )


def verify(plan, source, dest, engines):
    global_ops = plan.build_weights_mapping_operations(dest, source)
    peers = {}
    for op in global_ops:
        peers.setdefault((op.send_rank, op.recv_rank), []).append(op_key(op))
    for r in range(plan.world_size):
        local = plan.build_local_transfer_plan(dest, source, r)
        wanted = {
            j if i == r else i: ops for (i, j), ops in peers.items() if r in (i, j)
        }
        actual = {
            rank: [op_key(op) for op in ops] for rank, ops in local.operations.items()
        }
        if actual != wanted:
            raise AssertionError(f"local and global wire order disagree for rank {r}")
    for meta in source:
        target = next(p for p in dest if p.name == meta.name)
        values = (
            torch.arange(meta.global_numel, dtype=torch.long).reshape(meta.global_shape)
            + 1
        )
        # Deliberately strided views; values encode unique global coordinates.
        values = torch.stack((values, -values), -1)[..., 0]
        original = {
            s.global_rank + plan.infer_world_size: values[segment(s)]
            for s in meta.shards
        }
        expected = {
            e * plan.infer_instance_world_size + s.global_rank: values[segment(s)]
            for e in range(engines)
            for s in target.shards
        }
        got = {
            r: torch.zeros((*x.shape, 2), dtype=x.dtype)[..., 0]
            for r, x in expected.items()
        }
        counts = {r: torch.zeros_like(x) for r, x in got.items()}
        for op in global_ops:
            if op.recv_shard_meta.name != meta.name:
                continue
            if op.send_shard_meta.name != meta.name:
                raise AssertionError("parameter name mismatch")
            src = original[op.send_rank][op.train_slices]
            dst = got[op.recv_rank][op.inf_slices]
            if src.shape != dst.shape or tuple(src.shape) != tuple(op.overlap_shape):
                raise AssertionError("wrong slice extent")
            dst.copy_(src)
            counts[op.recv_rank][op.inf_slices] += 1
        for r in got:
            if not (counts[r] == 1).all() or not torch.equal(got[r], expected[r]):
                raise AssertionError(f"destination {r} differs in value or coverage")


class Reshard(unittest.TestCase):
    def exercise(self, source_spec, dest_spec, engines, seed):
        names = [
            "model.layers.7.self_attn.v_proj.weight",
            "model.layers.2.mlp.up_proj.weight",
        ]
        shape = (11, 17)
        src = [
            parts(n, shape, *source_spec, seed=seed + k) for k, n in enumerate(names)
        ]
        dst = [
            parts(n, shape, *dest_spec, seed=seed + 7 + k) for k, n in enumerate(names)
        ]
        builder = TransferPlanBuilder(
            len(dst[0].shards) * engines, len(src[0].shards), engines
        )
        verify(builder, src, dst[::-1], engines)


cases = [
    ((0, [], 2), (0, [7], 1), 1),
    ((1, [5], 1), (0, [], 1), 2),
    ((0, [6], 1), (0, [3], 1), 1),
    ((0, [], 2), (0, [], 1), 2),
    ((1, [2, 9, 15], 2), (0, [4], 2), 2),
    ((0, [1, 9], 1), (1, [3, 11], 1), 1),
]
for j, layout in enumerate(cases):
    for seed in (7, 71):
        setattr(
            Reshard,
            f"test_transfer_{j}_{seed}",
            lambda self, spec=layout, s=seed: self.exercise(*spec, s),
        )


def bad_metadata(kind, direction, local):
    name = "model.layers.2.self_attn.o_proj.weight"
    src, dst = [[parts(name, (8, 9), 0, [4])] for _ in range(2)]
    obj = src if direction == "src" else dst
    p = obj[0]
    last = p.shards[-1]
    if kind == "overlap_hole":
        last.global_offset = (3, 0)
    elif kind == "hole":
        last.shape = (3, 9)
        last.numel = 27
    elif kind == "negative":
        last.global_offset = (-1, 0)
    elif kind == "overflow":
        last.global_offset = (5, 0)
    elif kind == "bad_rank":
        last.global_rank = 2
    elif kind == "negative_rank":
        last.global_rank = -1
    elif kind == "duplicate":
        obj.append(copy.deepcopy(p))
    elif kind == "bad_numel":
        last.numel += 1
    elif kind == "bad_global_numel":
        p.global_numel += 1
    elif kind == "shape":
        p.global_shape = (9, 8)
    elif kind == "empty_replica":
        p.replicas[0].shards.clear()
    elif kind == "wrong_dims":
        last.global_offset = (4,)
    elif kind == "zero":
        last.shape = (0, 9)
        last.numel = 0
    else:
        raise AssertionError(kind)
    builder = TransferPlanBuilder(2, 2)
    if local:
        # In particular a defect on the other rank must be rejected before pruning.
        builder.build_weights_mapping_operations(
            dst, src, global_transfer_rank=2 if direction == "src" else 0
        )
    else:
        builder.build_local_transfer_plan(dst, src, 0)


class Invalid(unittest.TestCase):
    def check(self, kind, direction):
        for local in (False, True):
            with self.subTest(local=local):
                with self.assertRaises((ValueError, RuntimeError)):
                    bad_metadata(kind, direction, local)

    def test_large_logical_shape(self):
        # No tensor payload at planning time. This is > 2**32 elements.
        big = (65537, 131073)
        train = parts("model.embed_tokens.weight", big, 0, [12])
        infer = parts("model.embed_tokens.weight", big, 1, [2])
        ops = TransferPlanBuilder(2, 2).build_weights_mapping_operations(
            [infer], [train]
        )
        self.assertEqual(sum(math.prod(op.overlap_shape) for op in ops), math.prod(big))

    def test_rank_pruned_path(self):
        # Trigger the existing large-plan branch without allocating payloads.
        records = [parts(f"p{i}.weight", (8, 2), 0, [4]) for i in range(2501)]
        infer = copy.deepcopy(records)
        b = TransferPlanBuilder(2, 2)
        ops = b.build_local_transfer_plan(infer, records, 0).operations
        self.assertEqual(
            sum(math.prod(x.overlap_shape) for group in ops.values() for x in group),
            2501 * 8,
        )
        records[-1].shards[-1].global_offset = (3, 0)
        with self.assertRaises((ValueError, RuntimeError)):
            b.build_local_transfer_plan(infer, records, 2)

    def test_inconsistent_instance_count(self):
        with self.assertRaises((ValueError, RuntimeError)):
            b = TransferPlanBuilder(3, 2, 2)
            b.build_weights_mapping_operations(
                [parts("p", (8, 9), 0, [])], [parts("p", (8, 9), 0, [4])]
            )


for defect in (
    "overlap_hole",
    "hole",
    "negative",
    "overflow",
    "bad_rank",
    "negative_rank",
    "duplicate",
    "bad_numel",
    "bad_global_numel",
    "shape",
    "empty_replica",
    "wrong_dims",
    "zero",
):
    for side in ("src", "dst"):
        setattr(
            Invalid,
            f"test_{side}_{defect}",
            lambda self, k=defect, s=side: self.check(k, s),
        )
