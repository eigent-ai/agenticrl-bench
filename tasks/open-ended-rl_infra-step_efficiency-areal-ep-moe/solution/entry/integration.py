"""Install the author reference at the pinned AReaL worker boundaries."""
from importlib.machinery import PathFinder
import sys


def _adapter(models, capacity):
    from backend import ep_train
    from weftmoe.megatron import MegatronAdapter

    class RoutedAdapter(MegatronAdapter):
        def _make_forward(self):
            # Match the pinned adapter's separate shared-expert path. The
            # Megatron router and shared expert remain the model's own modules.
            def forward(layer, hidden_states, intermediate_tensors=None, padding_mask=None):
                if intermediate_tensors is not None:
                    raise ValueError("Partial expert recomputation is unsupported")
                if padding_mask is not None:
                    padding_mask = padding_mask.transpose(0, 1).bool()
                shared = layer.shared_experts_compute(hidden_states)
                probabilities, _ = layer.route(hidden_states, padding_mask)
                routed = ep_train(self, layer, hidden_states, probabilities)
                return (routed if shared is None else routed + shared), None

            return forward

    return RoutedAdapter(models, max_tokens=capacity, fp8=False, batch_invariant=True,
                         fuse_shared=False, fuse_grad_add=False)


def _megatron(module):
    actor = module.MegatronPPOActor
    initialize = actor.initialize
    step = actor.optimizer_step
    destroy = actor.destroy

    def initialize_moe(self, *args, **kwargs):
        result = initialize(self, *args, **kwargs)
        # Bound local rows by the whole microbatch even under sequence parallelism.
        limit = self.config.mb_spec.max_tokens_per_mb
        if not limit or limit <= 0:
            raise ValueError("Expected a finite microbatch token budget")
        self._reference_moe = _adapter(self.model, limit)
        self._reference_moe.prepare()
        return result

    def optimizer_step(self, *args, **kwargs):
        self._reference_moe.before_optimizer_step()
        result = step(self, *args, **kwargs)
        self._reference_moe.weights_updated()
        return result

    def teardown(self, *args, **kwargs):
        adapter = getattr(self, "_reference_moe", None)
        if adapter is not None:
            adapter.close_for_destroy()
            self._reference_moe = None
        return destroy(self, *args, **kwargs)

    actor.initialize = initialize_moe
    actor.optimizer_step = optimizer_step
    actor.destroy = teardown


def _residency(module):
    # AWEX can release model storage directly without calling engine.offload().
    residency = module.MegatronWeightResidency
    release = residency.release_memory

    def release_memory(self, tags=None):
        adapter = getattr(self._engine, "_reference_moe", None)
        if adapter is not None and (not tags or "weights" in tags):
            adapter.suspend()
        return release(self, tags)

    residency.release_memory = release_memory


def _server(module):
    backend = module.SGLangBackend
    launch = backend.launch_server

    def launch_server(self, server_args):
        # Keep w2 in its canonical layout and the shared expert separate.
        return launch(self, dict(server_args, moe_runner_backend="triton",
                                 disable_shared_experts_fusion=True))

    backend.launch_server = launch_server


def _install_inference():
    from backend import ep_infer
    from weftmoe import sglang
    from sglang.srt.layers.moe.fused_moe_triton.layer import FusedMoE

    sglang.install(batch_invariant=True)
    if FusedMoE.forward is not ep_infer:
        FusedMoE._reference_weft_forward = FusedMoE.forward
        FusedMoE.forward = ep_infer
    return sglang


def _receiver(module):
    # The pinned AWEX queue calls the receiver directly. A memory resume
    # allocates storage before this call actually installs the next version.
    receiver = module.AwexSGLangAdapter
    update = receiver.update_weights

    def update_weights(self, version):
        result = update(self, version)
        ready = getattr(self._scheduler, "_reference_weights_ready", None)
        if ready is not None:
            ready()
        return result

    receiver.update_weights = update_weights


def _scheduler(module):
    # Install in the scheduler process, before creation of the model runner.
    start = module.awex_run_scheduler_process
    plugin = module.AwexSchedulerPlugin
    transitions = plugin._patch_memory_transitions

    def start_scheduler(*args, **kwargs):
        _install_inference()
        return start(*args, **kwargs)

    def patch_transitions(self):
        scheduler = self._scheduler
        if getattr(scheduler, "_reference_bound", False):
            return
        transitions(self)
        from weftmoe import sglang

        runner = scheduler.tp_worker.model_runner
        release = scheduler.release_memory_occupation
        resume = scheduler.resume_memory_occupation
        held = set()
        waiting = object()

        def complete(tags):
            if held:
                held.difference_update(tags)
                if not held:
                    sglang.resume(runner)

        def suspend(request, *args, **kwargs):
            from sglang.srt.constants import GPU_MEMORY_ALL_TYPES

            if not held:
                sglang.suspend(runner)
            result = release(request, *args, **kwargs)
            held.update(request.tags or GPU_MEMORY_ALL_TYPES)
            if "weights" in held:
                held.add(waiting)
            return result

        def restore(request, *args, **kwargs):
            from sglang.srt.constants import GPU_MEMORY_ALL_TYPES

            result = resume(request, *args, **kwargs)
            complete(request.tags or GPU_MEMORY_ALL_TYPES)
            return result

        scheduler.release_memory_occupation = suspend
        scheduler.resume_memory_occupation = restore
        # SGLang caches bound callbacks before plugin binding. The pinned
        # AWEX plugin has already replaced those entries with its own
        # idempotent callbacks. Preserve those wrappers in the call chain.
        mapping = getattr(getattr(scheduler, "_request_dispatcher", None), "_mapping", {})
        for request_type, handler in list(mapping.items()):
            if handler == release:
                mapping[request_type] = suspend
            elif handler == resume:
                mapping[request_type] = restore
        scheduler._reference_weights_ready = lambda: complete([waiting])
        scheduler._reference_bound = True

    module.awex_run_scheduler_process = start_scheduler
    plugin._patch_memory_transitions = patch_transitions


_TARGETS = {
    "areal.engine.megatron_engine": _megatron,
    "areal.engine.megatron_utils.weight_residency": _residency,
    "areal.engine.sglang_remote": _server,
    "areal.engine.awex.plugins.sglang_plugin": _scheduler,
    "areal.engine.awex.adapters.sglang_adapter": _receiver,
}


class _WorkerImports:
    """Run one callback after the normal source loader executes each module."""

    @staticmethod
    def find_spec(fullname, path=None, target=None):
        callback = _TARGETS.get(fullname)
        if callback is None:
            return None
        spec = PathFinder.find_spec(fullname, path)
        if spec is None:
            return None
        execute = spec.loader.exec_module

        def load(module):
            execute(module)
            callback(module)

        spec.loader.exec_module = load
        return spec


def register():
    sys.meta_path.insert(0, _WorkerImports())
