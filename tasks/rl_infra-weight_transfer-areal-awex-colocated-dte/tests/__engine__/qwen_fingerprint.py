"""Reviewer-owned Qwen3 BF16 canonicalization. No AReaL/AWEX converter code."""

import hashlib
import re
from dataclasses import dataclass

import torch


@dataclass(frozen=True)
class Shape:
    layers: int = 28
    hidden: int = 1024
    ff: int = 3072
    vocab: int = 151936
    heads: int = 16
    groups: int = 8
    dim: int = 128


def schema(s):
    h, d = s.hidden, s.dim
    tensors = {"embed": ((s.vocab, h), 0), "final": ((h,), None)}
    for i in range(s.layers):
        tensors.update(
            {
                f"{i}.{key}": spec
                for key, spec in {
                    "q": ((s.heads * d, h), 0),
                    "k": ((s.groups * d, h), 0),
                    "v": ((s.groups * d, h), 0),
                    "o": ((h, s.heads * d), 1),
                    "qnorm": ((d,), None),
                    "knorm": ((d,), None),
                    "inorm": ((h,), None),
                    "postnorm": ((h,), None),
                    "gate": ((s.ff, h), 0),
                    "up": ((s.ff, h), 0),
                    "down": ((h, s.ff), 1),
                }.items()
            }
        )
    return tensors


TOP = {
    "embedding.word_embeddings.weight": "embed",
    "decoder.final_layernorm.weight": "final",
    "output_layer.weight": "head",
    "model.embed_tokens.weight": "embed",
    "model.norm.weight": "final",
    "lm_head.weight": "head",
}
SIMPLE = {
    "self_attention.linear_proj": "o",
    "self_attention.q_layernorm": "qnorm",
    "self_attention.k_layernorm": "knorm",
    "input_layernorm": "inorm",
    "pre_mlp_layernorm": "postnorm",
    "mlp.linear_fc2": "down",
    "self_attn.o_proj": "o",
    "self_attn.q_norm": "qnorm",
    "self_attn.k_norm": "knorm",
    "post_attention_layernorm": "postnorm",
    "mlp.down_proj": "down",
    "mlp.gate_proj": "gate",
    "mlp.up_proj": "up",
    "self_attn.q_proj": "q",
    "self_attn.k_proj": "k",
    "self_attn.v_proj": "v",
}


def unpack(name, t, s, tp):
    while name.startswith("module."):
        name = name[7:]
    if name.startswith("language_model."):
        name = name[15:]
    if name in TOP:
        return {TOP[name]: t}
    m = re.fullmatch(r"(?:decoder|model)\.layers\.(\d+)\.(.*)", name)
    if not m:
        raise ValueError(f"unknown model tensor {name}")
    i, x = m.groups()
    if x == "self_attention.linear_qkv.layer_norm_weight":
        return {i + ".inorm": t}
    if x == "mlp.linear_fc1.layer_norm_weight":
        return {i + ".postnorm": t}
    if not x.endswith(".weight"):
        raise ValueError(name)
    base = x[:-7]
    if base in SIMPLE:
        return {i + "." + SIMPLE[base]: t}
    if base == "self_attention.linear_qkv":
        heads = s.heads // s.groups
        # MCore stores groups as [q0, q1, ..., k, v] along output channels.
        blocks = t.reshape(s.groups // tp, heads + 2, s.dim, s.hidden)
        raw = [blocks[:, :heads], blocks[:, heads], blocks[:, heads + 1]]
        return {i + "." + k: v.reshape(-1, s.hidden) for k, v in zip("qkv", raw)}
    if base == "self_attn.qkv_proj":
        kv = s.groups * s.dim // tp
        return {
            i + "." + k: v
            for k, v in zip("qkv", t.split([s.heads * s.dim // tp, kv, kv], dim=0))
        }
    if base in ("mlp.linear_fc1", "mlp.gate_up_proj"):
        gate, up = t.chunk(2, dim=0)
        return {i + ".gate": gate, i + ".up": up}
    raise ValueError(f"unknown layer tensor {name}")


def hash_piece(x):
    # Keep temporary CPU buffers bounded even for the embedding.
    digest = hashlib.sha256()
    for rows in x.split(4096):
        digest.update(rows.contiguous().view(torch.uint8).numpy())
    return digest.hexdigest()


def pipeline_span(s, pp, pp_rank, cut=None):
    if pp not in (1, 2) or not 0 <= pp_rank < pp:
        raise ValueError("unsupported PP")
    if pp == 1:
        if cut is not None:
            raise ValueError("not a pipeline")
        return 0, s.layers
    # The frozen dense model has 28 layers, evenly split. A non-default cut is
    # only accepted from trusted CPU fixtures, never from a submitted model.
    if cut is None:
        if s.layers % 2:
            raise ValueError("expected an even layer count")
        cut = s.layers // 2
    if type(cut) is not int or not 0 < cut < s.layers:
        raise ValueError("bad pipeline cut")
    return (0, cut) if pp_rank == 0 else (cut, s.layers)


def keys(s, tp, rank, pp=1, pp_rank=0, *, cut=None):
    if tp not in (1, 2) or rank not in range(tp):
        raise ValueError("unsupported TP")
    start, stop = pipeline_span(s, pp, pp_rank, cut)

    # Both PP endpoints carry a physical copy of the tied embedding.
    def belongs(k):
        if k == "embed":
            return pp_rank in (0, pp - 1)
        if k == "final":
            return pp_rank == pp - 1
        return start <= int(k.split(".", 1)[0]) < stop

    return {
        f"{key}:{part}"
        for key, (_, axis) in schema(s).items()
        if belongs(key)
        for part in (["R"] if axis is None else range(2) if tp == 1 else [rank])
    }


@torch.no_grad()
def fingerprint(named, tp, rank, s=Shape(), *, pp=1, pp_rank=0, source=False, cut=None):
    start, stop = pipeline_span(s, pp, pp_rank, cut)
    expected = keys(s, tp, rank, pp, pp_rank, cut=cut)
    desc = schema(s)
    out = {}
    alias = {}
    for name, t in named:
        if t.dtype != torch.bfloat16:
            raise ValueError(f"wrong dtype {name}: {t.dtype}")
        # Copy one local parameter at a time. Never gather other ranks.
        for k, value in unpack(name, t.detach().cpu(), s, tp).items():
            if pp > 1:
                if (k == "head" and pp_rank != pp - 1) or (
                    k == "embed" and pp_rank != 0
                ):
                    raise ValueError("tied endpoint on wrong pipeline stage")
                if k not in ("embed", "head", "final"):
                    layer, suffix = k.split(".", 1)
                    global_layer = int(layer) + (start if source else 0)
                    if not start <= global_layer < stop:
                        raise ValueError(f"foreign layer {name} on PP stage {pp_rank}")
                    k = f"{global_layer}.{suffix}"
            dst = alias if k == "head" and pp == 1 else out
            key = "embed" if k == "head" else k
            size, axis = desc[key]
            shape = list(size)
            if axis is not None:
                shape[axis] //= tp
            if list(value.shape) != shape:
                raise ValueError(f"{name} {value.shape} != {shape}")
            if axis is None:
                pieces = [("R", value)]
            elif tp == 1:
                pieces = enumerate(value.chunk(2, dim=axis))
            else:
                pieces = [(rank, value)]
            for part, p in pieces:
                idx = f"{key}:{part}"
                if idx in dst:
                    raise ValueError(f"duplicate {idx}")
                dst[idx] = hash_piece(p)
    if out.keys() != expected:
        raise ValueError(f"incomplete parameters {expected ^ out.keys()}")
    if any(out[k] != v for k, v in alias.items()):
        raise ValueError("tied embedding and output disagree")
    return out
