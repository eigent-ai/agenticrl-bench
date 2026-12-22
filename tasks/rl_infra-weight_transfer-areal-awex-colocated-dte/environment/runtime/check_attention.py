"""Check the pinned bridge and attention layout choices without allocating a GPU."""

import os

from mbridge.core.parallel_states import ParallelStates
from mbridge.models.qwen3 import Qwen3Bridge
from megatron.core.transformer.enums import AttnBackend
from transformers import AutoConfig


def main():
    config = AutoConfig.from_pretrained(
        os.environ["BENCH_MODEL"], local_files_only=True
    )
    if config.model_type != "qwen3":
        raise ValueError("expected the Qwen3 fixture")
    # Every distinct training-side shape, with no distributed groups required.
    for tp, pp, cp in ((1, 1, 1), (2, 1, 1), (1, 2, 1), (1, 1, 2)):
        parallel = ParallelStates(tp_size=tp, pp_size=pp, cp_size=cp, vpp_size=None)
        actual = Qwen3Bridge(config, parallel_states=parallel).config
        expected = AttnBackend.fused if cp > 1 else AttnBackend.unfused
        if (
            actual.context_parallel_size != cp
            or actual.attention_backend != expected
            or not actual.qk_layernorm
        ):
            raise RuntimeError(f"Unexpected Qwen3 config for TP={tp} PP={pp} CP={cp}")
        print(f"Qwen3 TP={tp} PP={pp} CP={cp} attention={expected.name}")


if __name__ == "__main__":
    main()
