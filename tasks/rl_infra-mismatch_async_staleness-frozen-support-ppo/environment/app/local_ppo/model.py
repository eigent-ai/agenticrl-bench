"""Qwen with a replicated backbone and a rank-local vocabulary projection."""

from collections.abc import Sequence

import torch
import torch.distributed as dist
from torch.nn import functional as F

from .contracts import Rollout


class CausalPolicy:
    def __init__(self, model, tokenizer):
        self.model = model.requires_grad_(False)
        self.tokenizer = tokenizer
        self.norm = self.model.model.norm.float().weight
        self.vocab_size = model.config.vocab_size

    @classmethod
    def load(cls, path, device):
        from transformers import AutoModelForCausalLM, AutoTokenizer

        tokenizer = AutoTokenizer.from_pretrained(path, local_files_only=True)
        model = (
            AutoModelForCausalLM.from_pretrained(
                path,
                local_files_only=True,
                dtype=torch.bfloat16,
                attn_implementation="sdpa",
            )
            .to(device)
            .eval()
        )
        return cls(model, tokenizer)

    @property
    def device(self):
        return self.norm.device

    def tokenize(self, prompt):
        return tuple(self.tokenizer.encode(prompt, add_special_tokens=False))

    @torch.no_grad()
    def next_logits(self, tokens: tuple[int, ...]):
        ids = torch.tensor([tokens], device=self.device)
        hidden = self.model.model(input_ids=ids, use_cache=False).last_hidden_state[0, -1]
        return F.linear(hidden.float(), self.model.lm_head.weight.float())

    def shard_head(self):
        # The checkpoint ties the input embedding to the output projection.
        # Leave input lookups replicated, materialize only this rank's output rows.
        assert self.vocab_size % dist.get_world_size() == 0
        part = self.model.lm_head.weight.chunk(dist.get_world_size())[dist.get_rank()]
        head = torch.nn.Linear(part.size(1), part.size(0), bias=False, device="meta")
        head.weight = torch.nn.Parameter(part.float().clone(), requires_grad=False)
        self.model.lm_head = head
        self.norm.requires_grad_(True)

    def response_logits(self, rollouts: Sequence[Rollout]):
        """Teacher forcing. Position t predicts response[t] from its actual prefix."""
        rows = []
        width = max(len(r.response) for r in rollouts)
        for rollout in rollouts:
            prompt = rollout.request.prompt
            ids = torch.tensor([prompt + rollout.response[:-1]], device=self.device)
            hidden = self.model.model(input_ids=ids, use_cache=False).last_hidden_state
            response = hidden[0, len(prompt) - 1 :]
            rows.append(F.pad(response, (0, 0, 0, width - len(response))))
        return self.model.lm_head(torch.stack(rows).float())

    def step(self, loss, optimizer):
        optimizer.zero_grad()
        loss.backward()
        # Each local graph contains only the contribution of one output shard.
        dist.all_reduce(self.norm.grad, op=dist.ReduceOp.SUM)
        optimizer.step()
