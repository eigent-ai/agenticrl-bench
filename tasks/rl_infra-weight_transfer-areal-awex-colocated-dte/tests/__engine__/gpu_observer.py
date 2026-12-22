"""Owner-only instrumentation in a separate replay copy. No candidate API for writing evidence."""

import functools
import json
import os
from pathlib import Path
import socket
import time
import uuid

from qwen_fingerprint import fingerprint


def emit(event, **fields):
    import torch

    directory = Path(os.environ["REVIEW_EVIDENCE"])
    if event == "detection":
        directory = directory.with_name("detection")
    directory.mkdir(exist_ok=True)
    gpu = torch.cuda.get_device_properties(torch.cuda.current_device())
    obj = dict(
        event=event,
        pid=os.getpid(),
        host=socket.gethostname(),
        gpu=str(gpu.uuid),
        device=gpu.name,
        mono_ns=time.monotonic_ns(),
        **fields,
    )
    name = directory / (uuid.uuid4().hex + ".json")
    tmp = name.with_suffix(".partial")
    with tmp.open("x") as f:
        json.dump(obj, f, allow_nan=False, sort_keys=True)
    tmp.rename(name)


def install_detector(cls):
    original = cls.compute_masks

    @functools.wraps(original)
    def measured(self, names, tensors, version):
        outcome = original(self, names, tensors, version)
        if os.environ.get("REVIEW_EVIDENCE"):
            emit(
                "detection", v=version, inputs=len(names), available=outcome is not None
            )
        return outcome

    cls.compute_masks = measured


def install_trainer(cls):
    original = cls.optimizer_step

    @functools.wraps(original)
    def observed(self, *args, **kwargs):
        import torch
        from megatron.core import parallel_state as ps

        tp = ps.get_tensor_model_parallel_world_size()
        rank = ps.get_tensor_model_parallel_rank()
        fields = dict(
            tp=tp,
            rank=rank,
            dp=ps.get_data_parallel_world_size(with_context_parallel=False),
            replica=ps.get_data_parallel_rank(with_context_parallel=False),
            pp=ps.get_pipeline_model_parallel_world_size(),
            pp_rank=ps.get_pipeline_model_parallel_rank(),
            cp=ps.get_context_parallel_world_size(),
            cp_rank=ps.get_context_parallel_rank(),
        )
        models = self.model if isinstance(self.model, (list, tuple)) else [self.model]
        if len(models) != 1:
            raise ValueError("expected one model chunk")

        def live_weights():
            torch.cuda.synchronize()
            return fingerprint(
                models[0].named_parameters(),
                tp,
                rank,
                source=True,
                pp=fields["pp"],
                pp_rank=fields["pp_rank"],
            )

        seq = getattr(self, "_review_optimizer_count", 0)
        if not seq:
            emit("start", v=0, weights=live_weights(), **fields)
        outcome = original(self, *args, **kwargs)
        seq += 1
        self._review_optimizer_count = seq
        emit(
            "actor",
            v=seq,
            weights=live_weights(),
            updated=float(outcome["update_successful"]),
            norm=float(outcome["grad_norm"]),
            lr=float(outcome["lr"]),
            **fields,
        )
        return outcome

    cls.optimizer_step = observed


def reader_marks(model, fields):
    params = list(model.named_parameters())
    # On a PP=1 tied model named_parameters deduplicates the output head.
    # PP first stages have no head at all (PPMissingLayer).
    if fields["pp_rank"] == fields["pp"] - 1 and not any(
        n == "lm_head.weight" for n, _ in params
    ):
        params.append(("lm_head.weight", model.lm_head.weight))
    return fingerprint(
        params, fields["tp"], fields["rank"], pp=fields["pp"], pp_rank=fields["pp_rank"]
    )


def install_reader(cls):
    original = cls.execute_colocate_weight_update
    old_init = cls.__init__

    @functools.wraps(old_init)
    def init(self, *args, **kwargs):
        old_init(self, *args, **kwargs)
        scheduler = self._scheduler
        if not hasattr(scheduler, "_review_publication"):
            scheduler._review_publication = {"v": 0, "flushes": 0, "forwarded": None}
            state = scheduler._review_publication
            flush = scheduler.flush_cache

            @functools.wraps(flush)
            def observed_flush(*a, **kw):
                result = flush(*a, **kw)
                if result:
                    state["flushes"] += 1
                return result

            scheduler.flush_cache = observed_flush

    @functools.wraps(original)
    def observed(self, version):
        import torch

        from dte_wire import capture

        with capture() as live_wire:
            outcome = original(self, version)
        torch.cuda.synchronize()
        ctx = self._get_model_context()
        tp, rank = int(ctx["tp_size"]), int(ctx["tp_rank"])
        replica = int(self._legacy_engine_rank)
        scheduler = self._scheduler
        state = scheduler._review_publication
        pp = int(ctx["pp_size"])
        fields = dict(
            tp=tp,
            rank=rank,
            replica=replica,
            dp=2 // (tp * pp),
            pp=pp,
            pp_rank=int(ctx["pp_rank"]),
            cp=1,
            cp_rank=0,
        )
        marks = reader_marks(self._get_model(), fields)
        emit(
            "reader",
            transport=live_wire,
            v=version,
            weights=marks,
            flushes=state["flushes"],
            **fields,
        )
        state.update(v=version, fields=fields, forwarded=None, marks=marks)
        runner = scheduler.tp_worker.model_runner
        if not getattr(runner, "_review_installed", False):
            old = runner.forward

            @functools.wraps(old)
            def forward(forward_batch, *args, **kwargs):
                v = state["v"]
                ids = getattr(forward_batch, "input_ids", None)
                if (
                    v
                    and v != state["forwarded"]
                    and ids is not None
                    and ids.numel() > 0
                ):
                    current = reader_marks(runner.model, state["fields"])
                    if current != state["marks"]:
                        raise RuntimeError("served parameters diverged after handoff")
                result = old(forward_batch, *args, **kwargs)
                if (
                    v
                    and v != state["forwarded"]
                    and ids is not None
                    and ids.numel() > 0
                ):
                    emit(
                        "forward",
                        v=v,
                        **state["fields"],
                        tokens=ids.numel(),
                        flushes=state["flushes"],
                    )
                    state["forwarded"] = v
                return result

            runner.forward = forward
            runner._review_installed = True
        return outcome

    cls.__init__ = init
    cls.execute_colocate_weight_update = observed
