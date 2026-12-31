"""Build two runtime-critical FlashInfer extensions, with no GPU or prior cache."""

import shutil
from flashinfer.jit.comm import gen_trtllm_comm_module
from flashinfer.jit.sampling import gen_sampling_module

for recipe in (gen_sampling_module, gen_trtllm_comm_module):
    spec = recipe()
    spec.build(verbose=True)
    spec.aot_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(spec.jit_library_path, spec.aot_path)
    print(spec.name, spec.aot_path.stat().st_size, flush=True)
