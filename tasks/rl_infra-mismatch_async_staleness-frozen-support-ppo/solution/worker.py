"""Rollout and vocabulary-parallel PPO worker."""

from collections.abc import Callable, Sequence

import torch

from .contracts import Request, Rollout, TrainingResult
from .objective import ppo_actor_loss_fn


def sampling_distribution(logits: torch.Tensor, request: Request):
    """Compute the sampler's sorted token IDs and normalized log-probabilities."""
    values, ids = (logits.float() / request.temperature).sort(descending=True, stable=True)
    if request.top_k:
        values = values[: request.top_k]
        ids = ids[: request.top_k]
    if request.top_p < 1.0:
        probabilities = values.softmax(dim=-1)
        keep = probabilities.cumsum(dim=-1) - probabilities <= request.top_p
        values = values[keep]
        ids = ids[keep]
    return ids, values.log_softmax(dim=-1)


@torch.no_grad()
def decode(
    request: Request,
    next_logits: Callable[[tuple[int, ...]], torch.Tensor],
    generator: torch.Generator,
    *,
    sampling_mask_transfer: bool = False,
) -> Rollout:
    response = []
    old_logprobs = []
    support = [] if sampling_mask_transfer else None
    for _ in range(request.max_new_tokens):
        logits = next_logits(request.prompt + tuple(response))
        ids, logprobs = sampling_distribution(logits, request)
        draw = torch.multinomial(logprobs.exp(), 1, generator=generator).item()
        token = ids[draw].item()
        response.append(token)
        old_logprobs.append(logprobs[draw].item())
        if support is not None:
            support.append(tuple(ids.tolist()))
        if token == request.eos_token_id:
            break
    return Rollout(
        request,
        tuple(response),
        tuple(old_logprobs),
        None if support is None else tuple(support),
    )


def transfer(requests, source, wire, *, sampling_mask_transfer=False):
    """Send the variable-length tape once, before the trainer partitions it."""

    def send(items, dtype):
        return iter(wire.broadcast(list(items) if source is not None else None, dtype))

    rows = source or ()
    lengths = send((len(r.response) for r in rows), torch.int32)
    tokens = send((t for r in rows for t in r.response), torch.int32)
    scores = send((s for r in rows for s in r.old_logprobs), torch.float32)
    if sampling_mask_transfer:
        sizes = send((len(ids) for r in rows for ids in r.support), torch.int32)
        ids = send((i for r in rows for group in r.support for i in group), torch.int32)

    result = []
    for request in requests:
        length = next(lengths)
        response = tuple(next(tokens) for _ in range(length))
        old = tuple(next(scores) for _ in range(length))
        support = None
        if sampling_mask_transfer:
            support = tuple(tuple(next(ids) for _ in range(next(sizes))) for _ in range(length))
        result.append(Rollout(request, response, old, support))
    return result


def _global_sum(local, shard):
    if shard is None:
        return local
    # Only the value needs communication. Each rank differentiates its own summand.
    return shard.reduce(local, "sum") + (local - local.detach())


def _score(values, tokens, start, shard):
    peak = values.detach().amax(-1)
    if shard is not None:
        peak = shard.reduce(peak, "max")
    shifted = values - peak[..., None]
    denom = _global_sum(shifted.exp().sum(-1), shard)
    local_id = tokens - start
    owned = (local_id >= 0) & (local_id < values.size(-1))
    index = local_id.clamp(0, values.size(-1) - 1)
    selected = shifted.gather(-1, index[..., None]).squeeze(-1)
    numerator = _global_sum(torch.where(owned, selected, 0.0), shard)
    return numerator - denom.log()


def ppo(
    rollouts: Sequence[Rollout],
    logits: torch.Tensor,
    advantages: torch.Tensor,
    loss_mask: torch.Tensor,
    *,
    shard=None,
    eps_clip: float = 0.2,
    sampling_mask_transfer: bool = False,
) -> TrainingResult:
    """Apply clipped PPO to a padded minibatch of teacher-forced response logits."""
    tokens = torch.zeros_like(loss_mask, dtype=torch.long)
    old_logprobs = logits.new_zeros(loss_mask.shape, dtype=torch.float32)
    for row, rollout in enumerate(rollouts):
        length = len(rollout.response)
        tokens[row, :length] = torch.tensor(rollout.response, device=logits.device)
        old_logprobs[row, :length] = torch.tensor(
            rollout.old_logprobs, device=logits.device, dtype=torch.float32
        )

    start = shard.rank * logits.size(-1) if shard else 0
    vocab = logits.size(-1) * (shard.world_size if shard else 1)
    values = logits.float()
    if sampling_mask_transfer:
        keep = torch.zeros_like(logits, dtype=torch.bool)
        for row, rollout in enumerate(rollouts):
            support = rollout.support
            if support is None or len(support) != len(rollout.response):
                raise ValueError("One sampling support is required per response token")
            for pos, (sampled, ids) in enumerate(zip(rollout.response, support)):
                if (
                    not ids
                    or sampled not in ids
                    or len(ids) != len(set(ids))
                    or min(ids) < 0
                    or max(ids) >= vocab
                ):
                    raise ValueError("Invalid sampling support")
                local = [i - start for i in ids if start <= i < start + logits.size(-1)]
                keep[row, pos, local] = True
            # Padded rows still need a finite global normalizer.
            keep[row, len(rollout.response) :, 0] = True
        temperature = values.new_tensor([r.request.temperature for r in rollouts])
        values = (values / temperature[:, None, None]).masked_fill(~keep, -torch.inf)
    current = _score(values, tokens, start, shard)
    loss, stats = ppo_actor_loss_fn(
        current, old_logprobs, old_logprobs, advantages, eps_clip, loss_mask
    )
    return TrainingResult(
        loss,
        current,
        old_logprobs,
        stats["importance_weight"],
        stats["clip_mask"],
        loss_mask,
    )
