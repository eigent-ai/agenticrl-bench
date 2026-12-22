"""Independent checks for the local rollout-to-PPO path."""

import argparse
import dataclasses
import hashlib
import importlib
import json
import math
import os
import time
from pathlib import Path

import torch
import torch.distributed as dist
from torch.utils._python_dispatch import TorchDispatchMode

from local_ppo.contracts import Request
from local_ppo.model import CausalPolicy
from local_ppo.parallel import VocabShard, Wire, launch


def close(actual, expected, *, atol=3e-5, rtol=3e-5):
    torch.testing.assert_close(actual, expected, atol=atol, rtol=rtol)


def expected_support(raw, request):
    values = raw.detach().double()
    # Python orders ties by ID. Limit the sort to the top-k in the model cases.
    if 0 < request.top_k < len(values):
        cutoff = values.topk(request.top_k).values[-1]
        ids = torch.where(values >= cutoff)[0].tolist()
    else:
        ids = list(range(len(values)))
    cpu = values.cpu().tolist()
    ids.sort(key=lambda token: (-cpu[token], token))
    if request.top_k:
        ids = ids[: request.top_k]
    weight = [math.exp((cpu[i] - cpu[ids[0]]) / request.temperature) for i in ids]
    if request.top_p < 1.0:
        target = request.top_p * math.fsum(weight)
        total = 0.0
        end = 0
        for w in weight:
            if total > target:
                break
            total += w
            end += 1
        ids = ids[:end]
        weight = weight[:end]
    norm = math.fsum(weight)
    return {token: math.log(w / norm) if w else -math.inf for token, w in zip(ids, weight)}


def check_decode(worker, request, model, device, seed, *, enabled):
    observed = []

    def record(prefix):
        raw = model(prefix)
        observed.append((prefix, raw.detach().clone()))
        return raw

    generator = torch.Generator(device=device).manual_seed(seed)
    r = worker.decode(request, record, generator, sampling_mask_transfer=enabled)
    assert r.request == request
    assert 0 < len(r.response) == len(r.old_logprobs) == len(observed)
    assert len(r.response) == request.max_new_tokens or r.response[-1] == request.eos_token_id
    assert request.eos_token_id not in r.response[:-1]
    if enabled:
        assert r.support is not None, "filtered rollout has no saved support"
        assert len(r.support) == len(r.response)
    else:
        assert r.support is None, "disabled rollout retained support"
    for pos, (prefix, raw) in enumerate(observed):
        assert prefix == request.prompt + r.response[:pos], (
            "decode did not advance using the sampled token"
        )
        expected = expected_support(raw, request)
        token = r.response[pos]
        assert token in expected, "sampler emitted a token outside the filtered support"
        assert math.isclose(r.old_logprobs[pos], expected[token], abs_tol=3e-5)
        if enabled:
            ids = r.support[pos]
            assert len(ids) == len(expected) and set(ids) == expected.keys(), (
                "wrong per-position support"
            )
    return r


class Collectives(TorchDispatchMode):
    """Observe the real c10d calls made during a worker operation."""

    def __init__(self, allowed):
        self.allowed = allowed
        self.calls = self.elements = self.nbytes = 0

    def __torch_dispatch__(self, fn, types, args=(), kwargs=None):
        if "c10d" in fn.namespace:
            assert fn == self.allowed, f"unexpected worker collective {fn}"
            self.calls += 1
            for tensor in args[0]:
                self.elements += tensor.numel()
                self.nbytes += tensor.nbytes
        return fn(*args, **(kwargs or {}))


def reference_sum(local):
    # Assemble a separate FP64 reference graph by supplying only the peer contribution.
    peer = local.detach().clone()
    dist.all_reduce(peer)
    return local + (peer - local.detach())


def expected_ppo(batch, logits, advantages, mask, eps, enabled, start=None):
    expected_current, expected_old, terms, expected_ratio, clipped = [], [], [], [], []
    for b, t in mask.nonzero().tolist():
        r = batch[b]
        token = r.response[t]
        old = r.old_logprobs[t]
        if start is not None and enabled:
            # Reconstruct only the sparse support in the oracle. The worker sees
            # neither this vector nor any of the peer's logits.
            ids = list(r.support[t])
            indices = torch.tensor(ids, device=logits.device) - start
            owned = (indices >= 0) & (indices < logits.size(-1))
            local = logits[b, t, indices.clamp(0, logits.size(-1) - 1)].double()
            selected = reference_sum(local.masked_fill(~owned, 0))
            score = (selected / r.request.temperature).log_softmax(0)[ids.index(token)]
        elif start is not None:
            # The controlled legacy inputs have bounded logits. Only exchange two scalars.
            z = logits[b, t].double()
            action = z[token - start] if start <= token < start + len(z) else z[:0].sum()
            num, denom = reference_sum(torch.stack([action, z.exp().sum()]))
            score = num - denom.log()
        elif enabled:
            ids = r.support[t]
            z = logits[b, t, list(ids)].double() / r.request.temperature
            score = z[ids.index(token)] - torch.logsumexp(z, 0)
        else:
            z = logits[b, t].double()
            score = z[token] - torch.logsumexp(z, 0)
        ratio = (score - old).exp()
        raw = -advantages[b, t] * ratio
        clipped_value = -advantages[b, t] * ratio.clamp(1 - eps, 1 + eps)
        expected_current.append(score)
        expected_old.append(old)
        expected_ratio.append(ratio)
        clipped.append(bool(raw < clipped_value))
        terms.append(torch.maximum(raw, clipped_value))
    return (
        torch.stack(terms).mean(),
        torch.stack(expected_current),
        logits.new_tensor(expected_old, dtype=torch.float32),
        torch.stack(expected_ratio),
        mask.new_tensor(clipped),
    )


def compare_update(worker, batch, logits, advantages, mask, *, enabled, shard=None, norm=None):
    eps = 0.17
    args = dict(eps_clip=eps, sampling_mask_transfer=enabled)
    start = shard.rank * logits.size(-1) if shard else None
    expected = expected_ppo(batch, logits, advantages, mask, eps, enabled, start)
    before = mask.clone()
    with Collectives(torch.ops.c10d.allreduce_.default) as trace:
        got = worker.ppo(batch, logits, advantages, mask, shard=shard, **args)
    if shard:
        assert trace.calls == shard.calls > 0, "missing TP reduction"
        assert trace.elements == shard.elements <= 8 * mask.numel()
    assert torch.equal(mask, before)
    loss, current, old, ratio, clipped = expected
    close(got.logprobs[mask].double(), current)
    close(got.old_logprobs[mask], old, atol=0, rtol=0)
    close(got.ratio[mask].double(), ratio)
    assert torch.equal(got.clipped[mask], clipped), "wrong PPO clipping decision"
    assert torch.equal(mask, got.loss_mask), "loss mask changed"
    close(got.loss.double(), loss)
    inputs = (logits,) if norm is None else (logits, norm)
    with Collectives(None):
        actual_grad, *actual_norm = torch.autograd.grad(
            got.loss, inputs, retain_graph=norm is not None
        )
    wanted_grad, *wanted_norm = torch.autograd.grad(loss, inputs, retain_graph=norm is not None)
    close(actual_grad, wanted_grad, atol=3e-6)
    if norm is not None:
        close(actual_norm[0], wanted_norm[0], atol=3e-6)
        dist.all_reduce(wanted_norm[0])
    assert (actual_grad[~mask] == 0).all(), "masked/padded gradients"
    if enabled:
        for b, t in mask.nonzero().tolist():
            outside = torch.ones(logits.size(-1), device=logits.device, dtype=torch.bool)
            offset = start or 0
            outside[
                [i - offset for i in batch[b].support[t] if offset <= i < offset + len(outside)]
            ] = False
            assert (actual_grad[b, t, outside] == 0).all(), "gradient left frozen support"
    return got, bool(clipped.any()), bool((actual_grad != 0).any()), wanted_norm


def cpu(worker):
    device = "cpu"

    def toy(prefix):
        seed = sum((i + 9) * (x + 13) for i, x in enumerate(prefix))
        return torch.rand(53, generator=torch.Generator().manual_seed(seed)) * 3

    # Combine ties, top-p only, top-k only and both filters with heterogeneous temperatures.
    requests = [
        Request((3, 8, 5), 3, 0.64, 17, 0.82),
        Request((3,), 5, 1.28, 0, 0.37),
        Request((6, 7), 4, 0.92, 11, 1.0),
        Request((12,), 2, 1.62, 0, 1.0),
    ]
    rows = [
        check_decode(worker, r, toy, device, i + 9, enabled=True) for i, r in enumerate(requests)
    ]
    eos = Request((6, 1), 6, 0.75, 1, 0.9, eos_token_id=5)
    end = check_decode(
        worker,
        eos,
        lambda _: torch.tensor([0.0] * 5 + [1.0] + [0.0] * 47),
        device,
        8,
        enabled=True,
    )
    assert end.response == (5,) and end.support == ((5,),)
    tie = Request((3,), 2, 1.0, 7, 1.0)
    check_decode(worker, tie, lambda _: torch.zeros(53), device, 22, enabled=True)
    check_decode(worker, tie, lambda _: torch.zeros(53), device, 22, enabled=False)

    # Check sampling itself, e.g. a fake argmax sampler can return a plausible support and score.
    counts = torch.zeros(3)
    distribution = torch.tensor([0.64, 0.25, 0.11]).log()
    g = torch.Generator().manual_seed(713)
    for _ in range(900):
        r = worker.decode(Request((1,), 1), lambda _: distribution, g, sampling_mask_transfer=True)
        counts[r.response[0]] += 1
    close(counts / counts.sum(), distribution.exp(), atol=0.045, rtol=0)

    snapshots = [dataclasses.asdict(r) for r in rows]
    seen = {"clipped": False, "grad": False}
    for epoch, shards in enumerate([[[0, 1, 2, 3]], [[3, 1], [0, 2]], [[2], [1, 3, 0]]]):
        for indices in shards:
            batch = [rows[i] for i in indices]
            width = max(len(r.response) for r in batch) + 1
            logits = torch.randn(
                len(batch), width, 53, generator=torch.Generator().manual_seed(91 + epoch)
            )
            mask = torch.zeros(len(batch), width, dtype=torch.bool)
            for b, r in enumerate(batch):
                for t, token in enumerate(r.response):
                    logits[b, t] = toy(r.request.prompt + r.response[:t])
                    if epoch:
                        logits[b, t, token] += ((t % 3) - 1) * 0.6
                        outside = next((x for x in range(53) if x not in r.support[t]), None)
                        if outside is not None:
                            logits[b, t, outside] += 40.0
                    mask[b, t] = t != 1 or b % 2 == 1
            logits.requires_grad_()
            adv = torch.arange(mask.numel()).reshape_as(mask).float().remainder(3).sub(1.2)
            result, clipped, grad, _ = compare_update(
                worker, batch, logits, adv, mask, enabled=True
            )
            if epoch == 0:
                close(result.ratio[mask], torch.ones_like(result.ratio[mask]))
            seen["clipped"] |= clipped
            seen["grad"] |= grad
            compare_update(worker, batch, logits, adv, mask, enabled=False)
    assert all(seen.values()), seen
    assert [dataclasses.asdict(r) for r in rows] == snapshots, "PPO mutated the rollout tape"

    valid = rows[0]
    invalid = [
        None,
        (),
        ((),) + valid.support[1:],
        ((valid.response[0], 53),) + valid.support[1:],
        ((valid.response[0], -1),) + valid.support[1:],
        (((valid.response[0] + 1) % 53,),) + valid.support[1:],
        ((valid.response[0], valid.response[0]),) + valid.support[1:],
    ]
    for supports in invalid:
        bad = dataclasses.replace(valid, support=supports)
        logits = torch.zeros(1, len(valid.response), 53, requires_grad=True)
        mask = torch.ones(logits.shape[:2], dtype=torch.bool)
        for active in (True, False):
            mask[0, 0] = active
            try:
                worker.ppo([bad], logits, mask.float(), mask, sampling_mask_transfer=True)
            except ValueError:
                pass
            else:
                raise AssertionError("enabled PPO accepted invalid support")

    return {"device": device, "cases": "decode/filter/math/grad/PPO/legacy/ragged/epoch"}


def digest(rows):
    return hashlib.sha256(json.dumps([dataclasses.asdict(r) for r in rows]).encode()).digest()


def receive(worker, requests, source, device, *, enabled, vocab):
    # Supply only a digest for verification, never a second copy of the source tape.
    expected = digest(source) if source is not None else bytes(32)
    limit = 128 + 16 * sum(
        1 + r.max_new_tokens * (2 + ((r.top_k or vocab) if enabled else 0)) for r in requests
    )
    wire = Wire(device, limit)
    with Collectives(torch.ops.c10d.broadcast_.default) as trace:
        rows = worker.transfer(requests, source, wire, sampling_mask_transfer=enabled)
    assert wire.calls > 0 and trace.nbytes == wire.payload_bytes + 8 * wire.calls
    signature = torch.tensor(list(expected), dtype=torch.uint8, device=device)
    dist.broadcast(signature, src=0)
    assert digest(rows) == bytes(signature.tolist()), "corrupt or incomplete rollout transfer"
    return rows, wire


def distributed_fixture(worker, rank, device):
    """Both action owners, empty local sets, EOS, clipping and a dominant outsider."""
    requests = [
        Request((4,), 3, 0.72, 4),
        Request((4, 2), 4, 1.1, 1, eos_token_id=5),
        Request((6,), 2, 1.0, 0, 0.65),
    ]

    def fixture(prefix):
        z = torch.full((64,), -6.0, device=device)
        if prefix[:2] == (4, 2):
            z[5] = 10.0
        elif prefix[0] == 6:
            z[[42, 52]] = 1.0
        else:
            z[[7, 25, 32, 58]] = 1.0
        return z

    source = None
    if rank == 0:
        source = [
            check_decode(worker, req, fixture, device, i + 59, enabled=True)
            for i, req in enumerate(requests)
        ]
    rows, _ = receive(worker, requests, source, device, enabled=True, vocab=64)
    assert rows[1].response == (5,)
    assert all(set(ids) == {42, 52} for ids in rows[2].support)
    mask = torch.tensor([[1, 1, 1, 0], [1, 0, 0, 0], [1, 0, 0, 0]], device=device, dtype=torch.bool)
    adv = torch.tensor(
        [[1.0, -1.0, 0.7, 0.0], [-1.0, 0.0, 0.0, 0.0], [0.8, 1.0, 0.0, 0.0]], device=device
    )
    logits = torch.zeros(3, 4, 32, device=device)
    for t, token in enumerate(rows[0].response):
        logits[0, t, 1] = 80.0  # outside the frozen support on both ranks
        if token // 32 == rank:
            logits[0, t, token % 32] = (1.0, -1.0, 0.02)[t]
    shard = VocabShard(logits)
    result, clipped, nonzero, _ = compare_update(
        worker,
        rows,
        logits.requires_grad_(),
        adv,
        mask,
        enabled=True,
        shard=shard,
    )
    assert clipped and nonzero and result.clipped[0].tolist() == [True, True, False, False]
    compare_update(worker, rows, logits, adv, mask, enabled=False, shard=VocabShard(logits))
    return {"fixture_reductions": shard.calls}


def qwen(worker, rank, device, model_path):
    policy = CausalPolicy.load(model_path, device)
    prompts = (
        "Finish the sequence: January, February,",
        "One reason to preserve a forest is",
        "What is ten minus three? Answer in one short sentence.",
    )
    settings = [(3, 0.72, 37, 0.87), (6, 1.13, 257, 1.0), (4, 0.89, 11, 0.99)]
    requests = [Request(policy.tokenize(p), *params) for p, params in zip(prompts, settings)]
    assert len({len(r.prompt) for r in requests}) > 1
    source = legacy_source = None
    if rank == 0:
        source = [
            check_decode(worker, r, policy.next_logits, device, 908 + i, enabled=True)
            for i, r in enumerate(requests)
        ]
        legacy = check_decode(worker, requests[0], policy.next_logits, device, 908, enabled=False)
        assert legacy.response == source[0].response
        assert legacy.old_logprobs == source[0].old_logprobs
        legacy_source = [legacy]
    rows, wire = receive(worker, requests, source, device, enabled=True, vocab=policy.vocab_size)
    legacy_rows, legacy_wire = receive(
        worker, requests[:1], legacy_source, device, enabled=False, vocab=policy.vocab_size
    )
    snapshot = digest(rows)
    groups = [ids for r in rows for ids in r.support]
    assert len({len(s) for s in groups}) > 1
    policy.shard_head()
    width = policy.model.lm_head.weight.size(0)
    assert 2 * width == policy.vocab_size == 151936
    cross = sum(min(ids) < width <= max(ids) for ids in groups)
    assert cross > 0, "real support did not span both vocabulary shards"
    legacy_logits = policy.response_logits(legacy_rows)
    legacy_mask = torch.ones(legacy_logits.shape[:2], device=device, dtype=torch.bool)
    compare_update(
        worker,
        legacy_rows,
        legacy_logits,
        legacy_mask.float(),
        legacy_mask,
        enabled=False,
        shard=VocabShard(legacy_logits),
    )
    norm = policy.norm
    initial = norm.detach().clone()
    optimizer = torch.optim.SGD([norm], lr=0.06)
    epochs = [[[0, 1, 2]], [[2, 0], [1]], [[1, 0, 2]]]
    reductions = elements = steps = nonzero_steps = 0
    ratios = []
    for epoch, partitions in enumerate(epochs):
        for indices in partitions:
            batch = [rows[i] for i in indices]
            logits = policy.response_logits(batch)
            assert logits.size(-1) == width
            length = logits.new_tensor([len(r.response) for r in batch], dtype=torch.long)
            pos = torch.arange(logits.size(1), device=device)
            mask = pos < length[:, None]
            mask[:, 1] = False
            adv = (pos.float().remainder(3) - 1.5).expand_as(mask)
            shard = VocabShard(logits)
            result, _, nonzero, expected_norm = compare_update(
                worker,
                batch,
                logits,
                adv,
                mask,
                enabled=True,
                shard=shard,
                norm=norm,
            )
            ratios.append(result.ratio[mask].mean().item())
            if epoch == 0:
                # BF16 singleton decode versus teacher forcing may use different kernels.
                close(result.ratio[mask], torch.ones_like(result.ratio[mask]), atol=0.18, rtol=0)
            before = norm.detach().clone()
            policy.step(result.loss, optimizer)
            close(norm.grad, expected_norm[0], atol=3e-6)
            close(norm, before - 0.06 * expected_norm[0], atol=1e-6)
            assert torch.isfinite(norm.grad).all() and torch.count_nonzero(norm.grad)
            assert not torch.equal(norm, before), "no PPO parameter update"
            assert digest(rows) == snapshot, "rollout changed between epochs"
            reductions += shard.calls
            elements += shard.elements
            steps += 1
            nonzero_steps += int(nonzero)
    assert nonzero_steps and not torch.equal(norm, initial)
    return {
        "vocab_range": [rank * width, (rank + 1) * width],
        "response_tokens": len(groups),
        "candidate_ids": sum(map(len, groups)),
        "cross_shard_positions": cross,
        "tape_sha256": snapshot.hex(),
        "tape_bytes": wire.payload_bytes,
        "legacy_bytes": legacy_wire.payload_bytes,
        "tape_arrays": wire.calls,
        "ppo_reductions": reductions,
        "reduced_elements": elements,
        "optimizer_steps": steps,
        "nonzero_shard_steps": nonzero_steps,
        "mean_ratios": ratios,
        "norm_delta": (norm.detach() - initial).norm().item(),
    }


def check_rank(rank, device, path, model_path):
    worker = importlib.import_module("local_ppo.worker")
    if device.type == "cuda":
        torch.cuda.reset_peak_memory_stats()
    report = {
        "rank": rank,
        "pid": os.getpid(),
        "backend": dist.get_backend(),
        "device": str(device),
        **distributed_fixture(worker, rank, device),
    }
    if model_path:
        report.update(qwen(worker, rank, device, model_path))
    if device.type == "cuda":
        torch.cuda.synchronize()
        report.update(
            name=torch.cuda.get_device_name(device),
            peak_allocated_mib=round(torch.cuda.max_memory_allocated() / 2**20),
        )
    Path(path, f"rank-{rank}.json").write_text(json.dumps(report))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--gpu", action="store_true")
    mode.add_argument("--cpu-model", action="store_true")
    parser.add_argument("--model", default=os.getenv("FROZEN_PPO_MODEL", "/opt/qwen"))
    opts = parser.parse_args()
    torch.set_num_threads(2)
    start = time.monotonic()
    metrics = cpu(importlib.import_module("local_ppo.worker"))
    model_path = opts.model if opts.gpu or opts.cpu_model else None
    ranks = [json.loads(r) for r in launch(check_rank, model_path, gpu=opts.gpu)]
    assert [r["rank"] for r in ranks] == [0, 1]
    report = {"wall_seconds": round(time.monotonic() - start, 2), "cpu": metrics, "ranks": ranks}
    if opts.gpu:
        report["gpus"] = torch.cuda.device_count()
    print(json.dumps(report))


if __name__ == "__main__":
    main()
