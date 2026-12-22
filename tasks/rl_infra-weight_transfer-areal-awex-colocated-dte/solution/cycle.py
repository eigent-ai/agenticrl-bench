"""Two CPU ranks exercise the *reference* path; no score or GPU claim.

Real AdamW, AWEX conversion, Gloo metadata and delta sends. Use a dense
all-gather as the FULL oracle and count only its planned cross-rank slices.
Each process acts as both writer and reader, never as a CUDA IPC peer.
"""

import datetime
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

import torch
import torch.distributed as dist
import torch.multiprocessing as mp
from areal.engine.awex.adapters.megatron_adapter import AwexMegatronAdapter
from areal.engine.awex.adapters.sglang_adapter import _SingleInstanceMetaResolver
from areal.engine.awex.dte.colocate import Publication, apply_frame
from areal.engine.awex.dte.delta_detect import AdamWInversionDetector
from awex.meta.infer_meta_resolver import InferParamMetaResolver
from awex.meta.meta_server import MetaServerClient, start_meta_server, stop_meta_server
from awex.meta.train_meta_resolver import McoreParamMetaResolver
from awex.models.qwen3 import CONFIG
from awex.sharding.rank_info import RankInfo
from awex.transfer import nccl_stream_batch
from awex.transfer.transfer_plan import TransferPlanBuilder
from layouts import TOPO
from qwen_fingerprint import Shape, fingerprint, schema
from test_instrumentation import materialize

S = Shape(layers=4, hidden=32, ff=96, vocab=256, heads=8, groups=4, dim=4)
BF = torch.bfloat16
cfg = NS(
    architectures=["Qwen3ForCausalLM"],
    hidden_size=S.hidden,
    num_attention_heads=S.heads,
    num_key_value_heads=S.groups,
    head_dim=S.dim,
    num_hidden_layers=S.layers,
    intermediate_size=S.ff,
    vocab_size=S.vocab,
    tie_word_embeddings=True,
    model_type="qwen3",
)


def weights():
    rnd = torch.Generator().manual_seed(4567)
    return {
        name: torch.randn(dims, generator=rnd, dtype=BF)
        for name, (dims, axis) in schema(S).items()
    }


class Qwen3ForCausalLM:
    def __init__(self, mesh, rank, source, weights):
        self.config = cfg
        self.tp = rank % mesh.tp
        self.pp = rank % mesh.pp
        self.params = {
            name.removeprefix("module.module."): torch.nn.Parameter(t.detach().clone())
            for name, t in materialize(
                weights, S, mesh.tp, self.tp, source, pp=mesh.pp, pp_rank=self.pp
            )
        }
        if not source and mesh.pp == 1:
            self.params.pop("lm_head.weight")

    def named_parameters(self):
        return self.params.items()

    def named_buffers(self):
        return ()

    def state_dict(self):
        return self.params.copy()


def mpu(m, r):
    return RankInfo(
        tp_rank=r % m.tp,
        tp_size=m.tp,
        pp_rank=r % m.pp,
        pp_size=m.pp,
        dp_size=m.dp,
        dp_rank=r % m.dp,
        ep_rank=0,
        ep_size=1,
        ep_tp_rank=r % m.tp,
        ep_tp_size=m.tp,
        attn_tp_rank=r % m.tp,
        attn_tp_size=m.tp,
        attn_dp_rank=r % m.dp,
        world_size=2,
        global_rank=r,
        local_rank=0,
        engine_rank=0,
        is_infer=False,
        cp_rank=r % m.cp,
        cp_size=m.cp,
        cp_mode="none" if m.cp == 1 else "ring",
    )


def args_for(m):
    return NS(
        tp_size=m.tp,
        pp_size=m.pp,
        ep_size=1,
        dp_size=1,
        enable_dp_attention=False,
        device_backend="cuda",
        device="cuda",
        enable_dp_lm_head=False,
        enable_ep_moe=False,
        moe_dense_tp_size=None,
    )


def get_infer(m, w):
    raw = []
    c = args_for(m)
    for i in range(m.tp * m.pp):
        ctx = dict(
            scheduler=NS(server_args=c),
            tp_size=m.tp,
            tp_rank=i % m.tp,
            pp_size=m.pp,
            pp_rank=i % m.pp,
            dp_size=1,
            attn_tp_rank=i % m.tp,
            attn_tp_size=m.tp,
            attn_dp_rank=0,
            global_rank=i,
            world_size=m.pp * m.tp,
            local_rank=i,
        )
        model = Qwen3ForCausalLM(m, i, False, w)
        raw.append(
            InferParamMetaResolver._get_model_param_info(
                "sglang",
                c,
                convert_params=True,
                engine_rank=0,
                model=model,
                model_context=ctx,
            )
        )
    return _SingleInstanceMetaResolver(cfg, "sglang", c, raw).get_parameters_meta()


def get_train(m, n, w, r):
    info = mpu(m, r)
    eng = NS(
        engine_name="mcore",
        enable_debug_mode=False,
        model=[Qwen3ForCausalLM(m, r, True, w)],
    )
    conf = dict(
        hf_config=cfg,
        infer_atten_tp_size=n.tp,
        engine_name="sglang",
        infer_world_size=2,
    )
    with patch("awex.sharding.mcore_sharding.get_mcore_rank_info", return_value=info):
        resolver = McoreParamMetaResolver(eng, cfg, conf)
        return resolver.get_parameters_meta(), resolver.get_pp_stage_layer_id_map()


def reader_weights(mesh, rank, tensors):
    obj = Qwen3ForCausalLM(mesh, rank, False, tensors)
    info = mpu(mesh, rank)
    info.is_infer = True
    info.global_rank %= mesh.tp * mesh.pp
    info.world_size = mesh.tp * mesh.pp
    converter = CONFIG["sglang_converter"](cfg, args_for(mesh), info)
    result = {}
    for key, tensor in obj.named_parameters():
        for name, value in converter.convert_param(key, tensor.data):
            assert name not in result, name
            result[name] = value
    if mesh.pp == 1 and "lm_head.weight" not in result:
        result["lm_head.weight"] = result["model.embed_tokens.weight"]
    return obj, result


class Mini:
    def __init__(self, m, n, r, layer_map, w, own_group):
        self.r = r
        self.m = m
        self.group = dist.group.WORLD if m.dp * m.cp > 1 else own_group
        self.model = Qwen3ForCausalLM(m, r, True, w)
        self.models = list(self.model.params.values())
        self.ranges = {}
        self.masters = []
        for i, t in enumerate(self.models):
            # Alternate complete ownership with uneven rank-local ranges.
            size = t.numel()
            nown = dist.get_world_size(self.group)
            cut = size // 2 + 1 if i % 2 else (size if i % 4 else 0)
            start, end = (0, size) if nown == 1 else (0, cut, size)[r : r + 2]
            if start == end:
                continue
            self.ranges[t] = NS(start=start, end=end, size=end - start)
            self.masters.append(
                torch.nn.Parameter(t.detach().reshape(-1)[start:end].float().clone())
            )

        self.opt = torch.optim.AdamW(
            self.masters,
            lr=1.7e-5,
            betas=(0.9, 0.999),
            weight_decay=0.017,
            eps=1e-8,
            foreach=False,
        )
        inner = NS(
            optimizer=self.opt,
            model_float16_groups=[list(self.ranges)],
            shard_fp32_from_float16_groups=[self.masters],
            data_parallel_group=self.group,
            _get_model_param_range_map=lambda p: {"param": self.ranges[p]},
        )
        engine = NS(model=[self.model], tf_config=cfg, hf_config=cfg, optimizer=inner)
        self.ad = AwexMegatronAdapter(engine, NS())
        self.ad._rank_info = mpu(m, r)
        self.ad._weight_converter = CONFIG["mcore_converter"]()(
            cfg,
            self.ad._rank_info,
            dict(
                hf_config=cfg,
                train_pp_stage_layer_id_map=layer_map,
                infer_atten_tp_size=n.tp,
                engine_name="sglang",
                infer_world_size=2,
            ),
            cfg,
        )
        self.det = AdamWInversionDetector(self.ad)

    @torch.no_grad()
    def step(self, v):
        self.opt.param_groups[0]["_areal_last_step_lr"] = self.opt.param_groups[0]["lr"]
        for t, master in zip(self.ranges, self.masters, strict=True):
            master.grad = (master.detach().sin() + 0.5 * v).float()
        self.opt.step()
        for t in self.models:
            t.zero_()
        for t, master in zip(self.ranges, self.masters, strict=True):
            rg = self.ranges[t]
            t.view(-1)[rg.start : rg.end].copy_(master)
        if dist.get_world_size(self.group) > 1:
            for t in self.models:
                dist.all_reduce(t, group=self.group)
        return self.ad.get_local_shard_parameters()


def gather(local):
    data = [None, None]
    dist.all_gather_object(data, local)
    return data


def bits(obj, m, r, src):
    pars = list(obj.named_parameters())
    if not src and m.pp == 1:
        pars.append(("lm_head.weight", obj.params["model.embed_tokens.weight"]))
    return fingerprint(pars, m.tp, r % m.tp, S, source=src, pp=m.pp, pp_rank=r % m.pp)


def cycle(addr, r, label, m, n, w, singleton):
    src, mapping = get_train(m, n, w, r)
    dst = get_infer(n, w)
    actor = Mini(m, n, r, mapping, w, singleton)
    plan = TransferPlanBuilder(2, 2, n.dp)
    iclient = MetaServerClient(*addr)
    aclient = MetaServerClient(*addr)
    tx = Publication(aclient, 2 + r, 2, 2, 10)
    rx = Publication(iclient, r, 2, 2, 10)
    from check_wire import check_costs, check_ipc
    from dte_wire import summarize

    anchors = {}
    obs = []
    obj, targets = reader_weights(n, r, w)
    traffic = [0]
    # Use AWEX's production partitioning, peer order, P2POp batching and
    # waits. Gloo has no CUDA streams or asynchronous device work to drain.
    host = NS(create_stream=lambda: None, synchronize=lambda: None)
    with patch.object(nccl_stream_batch, "device_util", host):
        transport = nccl_stream_batch.NcclColocateStreamBatchTransport(r, 2)

    def measure(rank, world, sends, recvs, grp, coord, step):
        traffic[0] += sum(op.tensor.nbytes for ops in sends.values() for _, op in ops)
        with patch.object(nccl_stream_batch, "device_util", host):
            return transport.execute_recursive_partition_stream_transfer(
                rank, world, sends, recvs, grp, coord, step
            )

    reader = NS(
        _model_device=torch.device("cpu"),
        weights_update_group=dist.group.WORLD,
        _dte_transport=NS(execute_recursive_partition_stream_transfer=measure),
        infer_to_train_device_mapping={0: 2, 1: 3},
        train_to_infer_device_mapping={2: 0, 3: 1},
        transfer_rank=r,
        send_rank=r + 2,
        infer_world_size=2,
        rank_coordinate=str(r),
        training_params_meta=src,
        send_transfer_plan=plan.build_local_transfer_plan(dst, src, r + 2),
        transfer_plan=plan.build_local_transfer_plan(dst, src, r),
        parameters=targets,
    )
    with ThreadPoolExecutor(1) as pool:
        for v, expected in enumerate(("full", "delta", "delta", "full", "delta"), 1):
            traffic[0] = 0
            before = bits(obj, n, r, False)
            params = actor.step(v)
            future = pool.submit(rx.prepare, v, v > 1)
            frame = tx.encode(actor.det, params, v)
            future.result()
            assert tx.mode == rx.mode == expected, (
                "unexpected transfer mode",
                label,
                v,
                tx.mode,
                rx.mode,
                expected,
            )
            reader.deserialized_weights = frame if frame is not None else params

            def full(v):
                # CPU-only dense oracle, not the GPU transport.
                all_params = gather(params)
                for peer, ops in reader.transfer_plan.operations.items():
                    for op in ops:
                        k = op.recv_shard_meta.name
                        piece = all_params[peer - 2][k][op.train_slices]
                        if peer != r + 2:
                            traffic[0] += piece.nbytes
                        targets[k][op.inf_slices].copy_(piece)

            with torch.no_grad():
                apply_frame(reader, rx, v, full)
            ref = {}
            for data in gather(bits(actor.model, m, r, True)):
                for k, h in data.items():
                    assert ref.setdefault(k, h) == h, (label, v, "actor drift", k)
            after = bits(obj, n, r, False)
            assert after.keys() == before.keys() and any(
                after[k] != before[k] for k in after
            )
            for k, h in after.items():
                assert ref[k] == h, (label, v, r, "policy mismatch", k)
            d = summarize(reader.deserialized_weights)
            check_costs([d], tx.mode, anchors, r)
            check_ipc(dict(buffers=[d["logical_bytes"]], ipc=[d]), v, tx.mode)
            traffic_here = torch.tensor(
                [
                    sum(t.nbytes for t in reader.deserialized_weights.values()),
                    traffic[0],
                ]
            )
            dist.all_reduce(traffic_here)
            dist.barrier()
            tx.commit(v, actor.det)
            rx.commit(v)
            dist.barrier()
            obs.append(traffic_here.tolist())
    for col in range(2):
        a, b, c, d, e = [o[col] for o in obs]
        assert a == d and (not sum((a, b, c, e)) or b + c + e < 3 * a), (
            label,
            col,
            obs,
        )
    iclient.close()
    aclient.close()
    return obs


def run(r, store, folder, addr):
    torch.set_num_threads(1)
    dist.init_process_group(
        "gloo",
        rank=r,
        init_method=store,
        world_size=2,
        timeout=datetime.timedelta(seconds=45),
    )
    try:
        groups = [dist.new_group([i]) for i in range(2)]
        w = weights()
        import areal.engine.megatron_utils.megatron as mg

        with (
            patch.object(mg, "get_transformer_layer_offset", return_value=0),
            patch.object(
                mg.mpu, "get_expert_model_parallel_world_size", return_value=1
            ),
            patch.object(mg.mpu, "get_expert_model_parallel_rank", return_value=0),
        ):
            for label, (act, inf) in TOPO.items():
                obs = cycle(addr, r, label, act, inf, w, groups[r])
                (folder / f"{r}-{label}.json").write_text(json.dumps(obs))
                print(label, r, obs)
    finally:
        dist.destroy_process_group()


if __name__ == "__main__":
    if sys.flags.optimize:
        raise RuntimeError("requires assertions")
    d = Path(sys.argv[1])
    os.environ["DTE_STREAMING_RECONSTRUCT"] = "1"
    addr = start_meta_server("127.0.0.1")
    try:
        mp.start_processes(
            run, args=(f"file://{d}/store", d, addr), nprocs=2, start_method="fork"
        )
        stats = {}
        for label in TOPO:
            a, b = [json.loads((d / f"{r}-{label}.json").read_text()) for r in range(2)]
            assert len(a) == 5 and a == b, label
            stats[label] = a
        (d / "cycles.json").write_text(json.dumps(stats, indent=2) + "\n")
    finally:
        stop_meta_server()
