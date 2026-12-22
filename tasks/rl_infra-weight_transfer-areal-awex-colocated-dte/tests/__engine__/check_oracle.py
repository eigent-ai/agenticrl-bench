"""In-process probes of live conversion, worker wire, and failure boundaries."""

from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch, Mock

import torch

from areal.engine.awex.adapters.megatron_adapter import AwexMegatronAdapter
from areal.engine.awex.adapters.sglang_adapter import AwexSGLangAdapter
from areal.v2.inference_service.sglang.scheduler import AwexSchedulerBridge
from areal.v2.training_service.controller.controller import GatewayTrainController
from areal.v2.training_service.worker import app as train_service
from awex.models.qwen3 import CONFIG


class Fused(unittest.TestCase):
    def probe(self, tp, heads, groups, width):
        cfg = NS(
            num_attention_heads=heads,
            num_key_value_heads=groups,
            head_dim=width,
            hidden_size=19,
            architectures=["Qwen3ForCausalLM"],
        )
        rank = NS(tp_rank=tp - 1, attn_tp_size=tp, ep_rank=0)
        engine = NS(tp_size=tp, ep_size=1, device_backend="cuda")
        train = CONFIG["mcore_converter"]()(
            cfg, rank, {"infer_atten_tp_size": tp}, NS()
        )
        infer = CONFIG["sglang_converter"](cfg, engine, rank)
        g = groups // tp
        n = heads // groups
        # Shape includes noncontiguous inner strides and asymmetric GQA.
        rows = (n + 2) * width
        blocks = (
            torch.arange(g * rows * 19 * 2, dtype=torch.int32)
            .remainder(193)
            .bfloat16()
            .reshape(g, rows, 19, 2)[..., 1]
        )
        split = (
            blocks[:, : n * width],
            blocks[:, n * width : -width],
            blocks[:, -width:],
        )
        parts = [x.reshape(-1, 19).contiguous() for x in split]
        src = train._split_gqa_qkv(blocks.reshape(-1, 19))
        dst = dict(
            infer.convert_param(
                "model.layers.6.self_attn.qkv_proj.weight", torch.cat(parts)
            )
        )
        self.assertEqual(len(src), 3)
        for c, x, y in zip("qkv", parts, src):
            z = dst[f"model.layers.6.self_attn.{c}_proj.weight"]
            self.assertEqual(y.dtype, x.dtype)
            self.assertTrue(torch.equal(x, y))
            self.assertTrue(torch.equal(x, z))

    def test_gqa_tp1(self):
        self.probe(1, 16, 8, 8)

    def test_gqa_tp2(self):
        self.probe(2, 12, 4, 6)

    def test_gate_and_up_order(self):
        cfg = NS(
            num_attention_heads=8,
            num_key_value_heads=2,
            head_dim=4,
            hidden_size=16,
            architectures=["Qwen3ForCausalLM"],
        )
        converter = CONFIG["sglang_converter"](
            cfg,
            NS(tp_size=2, ep_size=1, device_backend="cuda"),
            NS(tp_rank=1, ep_rank=0),
        )
        a = torch.arange(16 * 24).reshape(16, 24).T.bfloat16()
        mapping = dict(
            converter.convert_param("model.layers.4.mlp.gate_up_proj.weight", a)
        )
        for kind, x in zip(("gate", "up"), a.chunk(2)):
            found = mapping[f"model.layers.4.mlp.{kind}_proj.weight"]
            self.assertTrue(torch.equal(x, found))


class WorkerBoundary(unittest.TestCase):
    def test_ack_after_reader_barrier(self):
        adapter = AwexMegatronAdapter(NS())
        events = []
        adapter.enable_colocate_memory_management = Mock()
        adapter.execute_colocate_weight_update = lambda v: events.append(v)
        adapter.finish_colocate_weight_update = (
            lambda training_world_size: events.append(("joined", training_world_size))
        )
        # Exercise the real worker queue. A fixed-arity inline stub rejects
        # compatible dispatchers that pass a timeout to this private helper.
        with (
            patch.object(train_service, "_engine", object()),
            patch(
                "areal.v2.training_service.worker.awex._create_training_adapter",
                return_value=adapter,
            ),
            patch.object(type(adapter), "parallelism_strategy", {"world_size": 2}),
        ):
            app = train_service.create_app(NS(host="127.0.0.1", port=12010))
            with app.test_client() as client:
                response = client.post(
                    "/awex/execute_colocate_weight_update", json={"version": 8}
                )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(events, [8, ("joined", 2)])
                body = response.get_json()
                self.assertEqual(body.get("version"), 8)
                self.assertIs(type(body["version"]), int)
                self.assertIn(body.get("status"), ("ok", "success"))

    def test_separate_inference_report(self):
        bridge = object.__new__(AwexSchedulerBridge)
        bridge._adapter = NS(parallelism_strategy={"world_size": 2})
        bridge._push_result = Mock()
        with patch(
            "torch.cuda.current_device", side_effect=AssertionError("no GPU expected")
        ):
            bridge.awex_report_parallelism(include_device=False)
        bridge._push_result.assert_called_once_with({"world_size": 2})

    def test_dont_retire_a_live_ipc_export(self):
        adapter = AwexMegatronAdapter(NS())
        lease = object()
        adapter._pending_ipc_export = lease
        with self.assertRaises(RuntimeError):
            adapter.teardown_colocate_weight_update()
        self.assertIs(adapter._pending_ipc_export, lease)

    def test_reader_failure_cannot_ack(self):
        from awex.meta.meta_server import MetaServerClient

        r = AwexSGLangAdapter(NS())
        # Ready adapters have a client. Allow the reader to scope its timeout
        # before the injected failure. Wait and notification are local mocks.
        r._legacy_meta_server_client = MetaServerClient("127.0.0.1", 12011)
        r._initialized = True
        r._colocate_init_fingerprint = ("pair",)
        r.wait_for_training_offloaded = Mock()
        r.resume_memory = Mock()
        r.signal_finished_weights_update = Mock()
        reader = Mock()
        reader.update_weights.side_effect = RuntimeError("read incomplete")
        r._ensure_reader = lambda: reader
        with patch("torch.cuda.synchronize"), self.assertRaises(RuntimeError):
            r.execute_colocate_weight_update(31)
        r.signal_finished_weights_update.assert_not_called()
        reader.update_weights.assert_called_once()
        r.resume_memory.assert_called_once()

    def test_contain_partial_commit(self):
        ctrl = GatewayTrainController("megatron", NS(backend="megatron:d2p1t1"), Mock())
        ctrl._colocate = True
        ctrl.rollout = Mock()
        ctrl._broadcast_awex_memory_op = Mock()
        ctrl._weight_update_ctrl = Mock()
        ctrl._weight_update_ctrl.update_weights.return_value = NS(
            status="error", error="missing ack", version=5
        )
        with self.assertRaises(RuntimeError):
            with ctrl.train_phase():
                ctrl.update_weights(NS(version=5))
        ctrl._weight_update_ctrl.update_weights.assert_called_once()
        ctrl.rollout.set_version.assert_not_called()
        ctrl.rollout.continue_generation.assert_not_called()
        ctrl.rollout.resume.assert_not_called()

    def test_noncolocated_continues_after_version(self):
        ctrl = GatewayTrainController("megatron", NS(backend="megatron:d2p1t1"), Mock())
        ctrl._colocate = False
        ctrl.rollout = Mock()
        ctrl._weight_update_ctrl = Mock()
        ctrl._weight_update_ctrl.update_weights.return_value = NS(
            status="ok", version=51, duration_ms=0
        )
        ctrl.update_weights(NS(version=51))
        order = [c[0] for c in ctrl.rollout.mock_calls]
        self.assertLess(order.index("set_version"), order.index("continue_generation"))
        ctrl.rollout.set_version.assert_called_once_with(51)
