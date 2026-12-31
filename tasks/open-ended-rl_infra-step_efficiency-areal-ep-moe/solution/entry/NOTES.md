# WeftMoE author reference

This example uses the pinned WeftMoE library and CUTLASS from the author's
checkout. It is ineligible as a participant submission under the from-scratch
rule. No end-to-end EP8 score has been measured.

The layer entry uses BF16 TensorRuntime with FP32 route probabilities. It
converts global IDs to int32 and zero-extends hidden dimensions to a multiple
of 256. The slice back to the original width and both weight pads participate
in autograd. Every rank agrees on a maximum row count, including empty
senders. The standalone autograd wrapper shares output storage through a
detached tensor inside its forward method so a discarded output releases
its tape. It checks the saved weight versions before calling the native
backward. Training and inference use separate growing workspaces. The first
call to a new shape or capacity can trigger compilation. The JIT needs
a writable executable cache outside this tree, CUDA 13 with SM103a support,
a driver, C++20, Ninja, PyTorch, Triton and NCCL. No download or pip
installation occurs. Keep this directory read-only during grading.

In candidate workers, sitecustomize registers hooks on the pinned AReaL
modules. Megatron runs its own router and shared expert. ep_train calls
WeftMoE's routed autograd function or the checkpoint pass without a tape.
Ordinary DDP hooks own gradient accumulation. SGLang selects the standard
BF16 weight layout and invokes ep_infer through FusedMoE.forward. It reads
the live w13 and w2 after AWEX updates. Dual-die placement, shared fusion,
direct gradient accumulation and quantization are disabled. This trades
packing and memory overhead for simpler weight ownership.

CPU validation covers source transport, dispatch and tensor contracts.
The standalone candidate passed the numerical and bitwise gates on eight
SM103 devices, including in-place weight updates. This does not validate
the complete PPO and online workloads. There is no native expert fallback.
