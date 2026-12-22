"""Small CPU examples for the extra axes. No GPU allocation or scoring."""

from types import SimpleNamespace as NS
import unittest

import torch
from awex.meta.train_meta_resolver import _build_pp_stage_layer_id_map
from areal.api.alloc_mode import ModelAllocation
from dte.core import DELTA_HEADER_NAME, DeltaHeader

from public_dte import entry


class ParallelExamples(unittest.TestCase):
    def test_stage_local_names(self):
        stages = [
            dict(
                rank_info=NS(pp_rank=stage, pp_size=2),
                params_meta=[
                    {"name": f"decoder.layers.{i}.mlp.linear_fc2.weight"}
                    for i in (1, 0)
                ],
            )
            for stage in (1, 0)
        ]
        self.assertEqual(
            _build_pp_stage_layer_id_map(stages),
            {(0, 0): {0: 0, 1: 1}, (1, 0): {0: 2, 1: 3}},
        )

    def test_cp_is_not_dp(self):
        dims = ModelAllocation.from_str("megatron:d1p1t1c2").parallel
        self.assertEqual((dims.world_size, dims.dp_size, dims.cp_size), (2, 1, 2))

    def test_source_expert_ownership(self):
        validate = entry().validate_delta
        name = "model.layers.2.mlp.experts.0.up_proj.weight"
        other = name.replace("experts.0", "experts.2")
        tensor = torch.ones(3, 5, dtype=torch.bfloat16)
        payload = {DELTA_HEADER_NAME: DeltaHeader(6, 5, 0, 1).to_tensor(), name: tensor}
        with self.assertRaises((ValueError, RuntimeError)):
            validate(payload, {other: (3, 5)}, base_version=5, version=6)
        decoded = validate(payload, {name: (3, 5)}, base_version=5, version=6)
        self.assertTrue(torch.equal(decoded.dense[name], tensor))
