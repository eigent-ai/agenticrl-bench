"""Launch two NCCL ranks, decode once and train the sharded policy for three epochs."""

import argparse
import os

import torch

from local_ppo.contracts import Request
from local_ppo.model import CausalPolicy
from local_ppo.parallel import VocabShard, Wire, launch
from local_ppo.worker import decode, ppo, transfer


def train(rank, device, path, model, enabled):
    policy = CausalPolicy.load(model, device)
    prompts = ("The first three prime numbers are", "Complete: Beijing is in")
    requests = [
        Request(policy.tokenize(prompt), i + 4, 0.85, 31, 0.93) for i, prompt in enumerate(prompts)
    ]
    source = None
    if rank == 0:
        generator = torch.Generator(device=device).manual_seed(27)
        source = [
            decode(r, policy.next_logits, generator, sampling_mask_transfer=enabled)
            for r in requests
        ]
    wire = Wire(device, max_bytes=8192)
    rollouts = transfer(requests, source, wire, sampling_mask_transfer=enabled)
    policy.shard_head()
    optimizer = torch.optim.SGD([policy.norm], lr=0.02)
    for epoch in range(3):
        batch = rollouts if epoch % 2 == 0 else rollouts[::-1]
        logits = policy.response_logits(batch)
        pos = torch.arange(logits.size(1), device=device)
        lengths = pos.new_tensor([len(rollout.response) for rollout in batch])
        mask = pos < lengths[:, None]
        shard = VocabShard(logits)
        result = ppo(
            batch,
            logits,
            torch.ones_like(mask, dtype=torch.float32),
            mask,
            shard=shard,
            sampling_mask_transfer=enabled,
        )
        policy.step(result.loss, optimizer)
        print(
            f"rank={rank} local_vocab={logits.size(-1)} tape_bytes={wire.payload_bytes} "
            f"reductions={shard.calls} epoch={epoch} mean_ratio={result.ratio[mask].mean().item():.5f}"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default=os.getenv("FROZEN_PPO_MODEL", "/opt/qwen"))
    parser.add_argument("--sampling-mask-transfer", action="store_true")
    args = parser.parse_args()
    launch(train, args.model, args.sampling_mask_transfer)
