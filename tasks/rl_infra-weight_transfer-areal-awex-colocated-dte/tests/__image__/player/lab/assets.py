"""Verify the immutable fixtures before training (stdlib only)."""

from hashlib import sha256
import json
import os
from pathlib import Path


def verify(path, expected):
    h = sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    if h.hexdigest() != expected:
        raise RuntimeError(f"fixture changed: {path.name}")


def validate(full=False):
    model = Path(os.environ["BENCH_MODEL"])
    for k, h in {
        "config.json": "660db3b73d788119c04535e48cf9be5f55bc3100841a718637ae695b442f27dd",
        "tokenizer.json": "aeb13307a71acd8fe81861d94ad54ab689df773318809eed3cbe794b4492dae4",
        "tokenizer_config.json": "d5d09f07b48c3086c508b30d1c9114bd1189145b74e982a265350c923acd8101",
    }.items():
        verify(model / k, h)
    if full:
        verify(
            model / "model.safetensors",
            "f47f71177f32bcd101b7573ec9171e6a57f4f4d31148d38e382306f42996874b",
        )
    spider = Path(os.environ["BENCH_DATA"])
    spec = spider / "manifest.json"
    verify(spec, "6cd43c60d2b3b10120cb5bb97845a265767db63ff7cd6b13527b20fb8e208a2f")
    for name, h in json.loads(spec.read_text())["sha256"].items():
        verify(spider / name, h)
    print("Fixtures verified; full model checksum:", full, flush=True)


if __name__ == "__main__":
    validate(full=True)
