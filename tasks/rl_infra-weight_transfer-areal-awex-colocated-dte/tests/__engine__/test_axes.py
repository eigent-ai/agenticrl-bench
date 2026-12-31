"""Checks of independent evidence. These cases cannot issue a GPU verdict."""

from copy import deepcopy
from dataclasses import replace
from unittest.mock import patch
from types import SimpleNamespace as NS
import unittest

import torch

from check_gpu import compare
from check_wire import check_wire
from gpu_observer import reader_marks
import judge
from layouts import LAYOUTS, TOPO
from qwen_fingerprint import fingerprint, keys, schema
from test_instrumentation import events, materialize, TINY
from test_wire import record


def sample(shape):
    g = torch.Generator().manual_seed(17)
    return {
        k: torch.randn(size, generator=g, dtype=torch.bfloat16)
        for k, (size, _) in schema(shape).items()
    }


class Pipeline(unittest.TestCase):
    def test_canonical_identity(self):
        shape = replace(TINY, layers=28)
        rows = sample(shape)
        full = fingerprint(materialize(rows, shape, 1, 0, False), 1, 0, shape)
        self.assertEqual(len(full), 507)
        for actor in (False, True):
            for cut in (14, 11):
                marks = []
                for stage in (0, 1):
                    tensors = materialize(
                        rows, shape, 1, 0, actor, pp=2, pp_rank=stage, cut=cut
                    )
                    marks.append(
                        fingerprint(
                            tensors,
                            1,
                            0,
                            shape,
                            pp=2,
                            pp_rank=stage,
                            source=actor,
                            cut=cut,
                        )
                    )
                self.assertEqual(set(marks[0]) & set(marks[1]), {"embed:0", "embed:1"})
                self.assertEqual({**marks[0], **marks[1]}, full)
                self.assertEqual({**marks[1], **marks[0]}, full)

    def test_reject_misindexed_or_missing_layers(self):
        data = sample(TINY)
        for actor in (False, True):
            tensors = list(materialize(data, TINY, 1, 0, actor, pp=2, pp_rank=1))
            swapped = [
                (
                    n.replace(".layers.0.", ".layers.1.")
                    if actor
                    else n.replace(".layers.1.", ".layers.0."),
                    t,
                )
                for n, t in tensors
            ]
            for modified in (
                swapped,
                tensors[:-1],
                tensors[1:],
                tensors + [tensors[-1]],
                [
                    (
                        n.replace("lm_head", "model.embed_tokens").replace(
                            "output_layer", "embedding.word_embeddings"
                        ),
                        t,
                    )
                    for n, t in tensors
                ],
            ):
                with self.assertRaises(ValueError):
                    fingerprint(modified, 1, 0, TINY, pp=2, pp_rank=1, source=actor)

    def test_reader_without_head_on_stage_zero(self):
        data = sample(TINY)
        for stage in (0, 1):
            params = dict(materialize(data, TINY, 1, 0, False, pp=2, pp_rank=stage))
            model = NS(named_parameters=params.items)
            if stage == 1:
                model.lm_head = NS(weight=params.pop("lm_head.weight"))
            with patch(
                "gpu_observer.fingerprint",
                side_effect=lambda *a, **kw: fingerprint(*a, s=TINY, **kw),
            ):
                marks = reader_marks(model, dict(rank=0, tp=1, pp=2, pp_rank=stage))
            self.assertEqual(marks.keys(), keys(TINY, 1, 0, 2, stage))


class Identity(unittest.TestCase):
    def test_no_implicit_axes(self):
        for layout in LAYOUTS:
            good = events(layout)
            self.assertEqual(
                compare(good, layout, TINY)["logical_parts"], len(keys(TINY, 1, 0))
            )
            for other in set(LAYOUTS) - {layout}:
                with (
                    self.subTest(layout=layout, other=other),
                    self.assertRaises(ValueError),
                ):
                    compare(good, other, TINY)
            for field in (
                "dp",
                "cp",
                "pp",
                "tp",
                "rank",
                "replica",
                "pp_rank",
                "cp_rank",
            ):
                bad = deepcopy(good)
                del bad[-1][field]
                with self.assertRaises(ValueError):
                    compare(bad, layout, TINY)

    def test_cp_replica_and_pp_alias_drift(self):
        for layout, role, axis in (
            ("E", "actor", "pp_rank"),
            ("G", "reader", "pp_rank"),
            ("F", "actor", "cp_rank"),
            ("H", "actor", "cp_rank"),
        ):
            for fault in ("duplicate", "loss", "drift", "rank_bool", "missing_part"):
                rows = events(layout)
                row = next(
                    r
                    for r in rows
                    if r["event"] == role and r["v"] == 3 and r[axis] == 1
                )
                if fault == "loss":
                    rows.remove(row)
                elif fault == "drift":
                    row["weights"]["embed:1"] = "1" * 64
                elif fault == "missing_part":
                    del row["weights"]["embed:1"]
                elif fault == "rank_bool":
                    row[axis] = True
                else:
                    row[axis] = 0
                with (
                    self.subTest(layout=layout, fault=fault),
                    self.assertRaises(ValueError),
                ):
                    compare(rows, layout, TINY)

    def test_pp_serve_order(self):
        for fault in ("no_forward", "early_peer"):
            rows = events("G")
            row = next(
                r
                for r in rows
                if r["event"] == "forward" and r["pp_rank"] == 0 and r["v"] == 4
            )
            if fault == "no_forward":
                rows.remove(row)
            else:
                row["mono_ns"] = 412  # after own reader but not the other stage
            with self.assertRaises(ValueError):
                compare(rows, "G", TINY)

    def test_missing_cross_device_anchors(self):
        for layout in ("B", "E", "G"):
            data = record(layout)
            for r in data[0]:
                if r["event"] == "reader":
                    r["transport"].update(sent=0, received=0, traffic={})
            with self.assertRaisesRegex(ValueError, "cross-GPU anchor"):
                check_wire(*data)


class Completion(unittest.TestCase):
    def test_gate_matrix(self):
        self.assertEqual(LAYOUTS, tuple("ABCDEFGH"))
        self.assertEqual(len(set(TOPO.values())), 8)
        ident = dict(archive="test")
        rows = [
            dict(
                layout=letter,
                archive=ident["archive"],
                metrics=dict(
                    source="one",
                    gpus=["0", "1"],
                    device_proof="supervisor",
                    successful_steps=5,
                    layout=letter,
                ),
                wire={str(i): {} for i in range(1, 6)},
            )
            for i, letter in enumerate(LAYOUTS)
        ]
        with patch.object(judge, "cpu_receipt", return_value={}):

            def score(data):
                return judge.final(None, ident, {}, data)["reward"]

            self.assertEqual(score(rows), 1)
            for wrong in (
                rows[:4],
                rows[:-1],
                rows + rows[-1:],
                rows[::-1],
                rows[:7] + [rows[2]],
            ):
                with self.assertRaises(ValueError):
                    score(wrong)
            for k, v in (
                ("layout", "C"),
                ("successful_steps", 4),
                ("source", "other"),
                ("device_proof", "unknown"),
                ("gpus", ["2", "3"]),
            ):
                modified = deepcopy(rows)
                modified[7]["metrics"][k] = v
                with self.assertRaises(ValueError):
                    score(modified)
