"""Select SM103 when rebuilding training extensions in the pinned SGLang recipe."""
import sys
from pathlib import Path


# The upstream image recreates its Python environment. Its lockfile installs
# flashinfer-python but omits the offline kernels for the SGLang workers.
FLASHINFER = "https://github.com/flashinfer-ai/flashinfer/releases/download/v0.6.18"
KERNELS = {
    "flashinfer_cubin-0.6.18-py3-none-any.whl":
        "2dd65c0fcfc6bc44c67f148530de5372979c2e3d260e47935730f94156d4d873",
    "flashinfer_jit_cache-0.6.18%2Bcu130-cp39-abi3-manylinux_2_28_x86_64.whl":
        "428a47a554ade93c30a818e142b781df58582bf056bab94611fb4c906cc366bf",
}


def recipe(path):
    original = path.read_text()
    start = original.index("FROM ${SGLANG_BASE_IMAGE} AS sglang-deps")
    result = "ARG SGLANG_BASE_IMAGE=lmsysorg/sglang:v0.5.20-cu130-runtime\n" + original[start:]
    result = result[:result.index("FROM sglang-inference AS sglang-inference-local")]
    for old, new in (
        ('TORCH_CUDA_ARCH_LIST="8.0 8.9 9.0 9.0a"', 'TORCH_CUDA_ARCH_LIST="10.3"'),
        ('TORCH_CUDA_ARCH_LIST="9.0 9.0a"', 'TORCH_CUDA_ARCH_LIST="10.3"'),
        ('NVTE_CUDA_ARCHS="80;89;90"', 'NVTE_CUDA_ARCHS="103"'),
    ):
        if result.count(old) != 1:
            raise ValueError(f"Unexpected upstream architecture setting {old}")
        result = result.replace(old, new)
    wheels = " ".join(f"'{FLASHINFER}/{name}#sha256={digest}'" for name, digest in KERNELS.items())
    return result + (
        f"\nRUN uv pip install --no-cache --no-deps {wheels}\n"
        "RUN python -c 'from importlib.metadata import version; "
        "assert version(\"flashinfer-python\") == version(\"flashinfer-cubin\") == \"0.6.18\"; "
        "assert version(\"flashinfer-jit-cache\") == \"0.6.18+cu130\"'\n"
    )


if __name__ == "__main__":
    sys.stdout.write(recipe(Path(sys.argv[1])))
