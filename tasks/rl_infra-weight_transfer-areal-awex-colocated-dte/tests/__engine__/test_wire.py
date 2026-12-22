"""Negative controls for the observer and the byte comparison. Synthetic; no GPU scores."""

import unittest

import torch

from dte_wire import summarize, H, IDX, VAL
from check_wire import check_wire
from test_instrumentation import events
from layouts import LAYOUTS


def example(v):
    if v in (1, 4):
        return {"weight": torch.zeros(600, dtype=torch.bfloat16)}
    return {
        H: torch.tensor([0x41574558, 1, v, v - 1, 1, 0], dtype=torch.int64),
        "weight" + IDX: torch.tensor([1, 2, 12], dtype=torch.int32),
        "weight" + VAL: torch.tensor([-0.0, 2.0, 1.0], dtype=torch.bfloat16),
    }


def record(layout="B"):
    trace = events(layout)
    masks = []
    for r in trace:
        v = r["v"]
        if r["event"] == "actor" and v in (2, 3, 5):
            masks.append(
                dict(
                    r,
                    event="detection",
                    available=True,
                    inputs=1,
                    mono_ns=r["mono_ns"] + 1,
                )
            )
        if r["event"] == "reader":
            data = summarize(example(v))
            p2p = 0 if layout in "ADFH" else 560 if v in (1, 4) else 48
            r["transport"] = dict(
                ipc=[data],
                buffers=[data["logical_bytes"]],
                sent=p2p,
                received=p2p,
                traffic={"sent:torch.bfloat16": p2p, "received:torch.bfloat16": p2p},
            )
    return trace, masks, layout, [2] * 5


class Wire(unittest.TestCase):
    def test_valid_chain(self):
        for layout in LAYOUTS:
            output = check_wire(*record(layout))
            self.assertEqual(output["2"]["ipc"], 132)
            self.assertEqual(output["5"]["p2p"], 96 if layout in "BCEG" else 0)
            self.assertEqual(output["4"]["ipc"], 2400)

    def test_size_limits(self):
        from check_wire import physical_bytes
        from layouts import PP, TP, CP, DP
        from qwen_fingerprint import Shape

        # Two tied names and two layers. Count four attention matrices, three
        # MLP matrices and the four replicated vectors per layer independently.
        s = Shape(layers=2, hidden=8, ff=20, vocab=128, heads=4, groups=2, dim=4)
        n = 2 * (8 * (16 + 8 + 8 + 16) + 3 * 8 * 20) + 2 * 128 * 8
        norms = 2 * (4 + 4 + 8 + 8) + 8
        self.assertEqual(physical_bytes(TP, s), 2 * (n + 2 * norms))
        self.assertEqual(physical_bytes(PP, s), 2 * (n + norms))
        for replica in (CP, DP):
            self.assertEqual(physical_bytes(replica, s), 4 * (n + norms))
        for plane in ("IPC", "P2P"):
            data = record()
            check_wire(*data, shape=s)
            for r in data[0]:
                if r["event"] != "reader" or r["v"] not in (1, 4):
                    continue
                t = r["transport"]
                if plane == "IPC":
                    t["buffers"] = [100000]
                else:
                    t.update(
                        sent=100000,
                        received=100000,
                        traffic={k: 100000 for k in t["traffic"]},
                    )
            with self.assertRaisesRegex(ValueError, "inflated " + plane):
                check_wire(*data, shape=s)

    def test_mixed(self):
        x = example(2)
        x[H][5] = 1
        x["other"] = torch.ones(4, dtype=torch.bfloat16)
        summary = summarize(x)
        self.assertEqual(summary["dense_bytes"], 8)
        self.assertEqual(summary["logical_bytes"], 74)
        x["weight"] = x["other"]
        with self.assertRaises(RuntimeError):
            summarize(x)

    def test_per_tensor_break_even(self):
        for n in (4, 3, 2):
            data = record()
            for r in data[0]:
                if r["event"] != "reader":
                    continue
                v = r["v"]
                payload = example(v)
                if v in (1, 4):
                    payload["tiny"] = torch.ones(n, dtype=torch.bfloat16)
                else:
                    payload["tiny" + IDX] = torch.zeros(1, dtype=torch.int32)
                    payload["tiny" + VAL] = torch.ones(1, dtype=torch.bfloat16)
                    payload[H][4] += 1
                info = summarize(payload)
                r["transport"].update(buffers=[info["logical_bytes"]], ipc=[info])
            if n == 4:
                check_wire(*data)
            else:
                with self.assertRaisesRegex(ValueError, "not cheaper"):
                    check_wire(*data)

    def test_anchor_key_and_cost_binding(self):
        for mistake in ("name", "volume", "anchor", "dense"):
            data = record()
            v = 4 if mistake == "anchor" else 3
            row = next(r for r in data[0] if r["event"] == "reader" and r["v"] == v)
            t = row["transport"]
            ipc = t["ipc"][0]
            costs = ipc["costs"]
            if mistake == "volume":
                costs["weight"] = [4, 2, 0]
            elif mistake == "dense":
                x = {
                    H: torch.tensor([0x41574558, 1, 3, 2, 0, 1]),
                    "weight": torch.ones(2, dtype=torch.bfloat16),
                }
                t.update(ipc=[summarize(x)], buffers=[52])
            else:
                costs["fake"] = costs.pop("weight")
            with self.subTest(case=mistake), self.assertRaises(ValueError):
                check_wire(*data)

    def test_bad_baseline_or_fake_header(self):
        data = record()
        target = next(
            r["transport"] for r in data[0] if r["event"] == "reader" and r["v"] == 5
        )
        for field in range(6):
            target["ipc"][0]["header"][field] += 1
            with self.assertRaises(ValueError):
                check_wire(*data)
            target["ipc"][0]["header"][field] -= 1

    def test_missing_optimizer_or_p2p(self):
        rows, det, layout, changes = record()
        with self.assertRaises(ValueError):
            check_wire(rows, det[:-1], layout, changes)
        with self.assertRaises(ValueError):
            check_wire(rows, det, layout, [1, 0, 0, 1, 0])
        for r in rows:
            if r["event"] == "reader" and r["v"] == 5:
                r["transport"]["sent"] = 0
                break
        with self.assertRaises(ValueError):
            check_wire(rows, det, layout, changes)

    def test_padding_hidden_dense_and_overcommunication(self):
        for bad in ["padded", "remote", "dense", "no_delta", "no_buffer"]:
            data = record()
            for row in data[0]:
                if row["event"] != "reader" or row["v"] in (1, 4):
                    continue
                t = row["transport"]
                if bad == "padded":
                    t["buffers"] = [1200]
                elif bad == "remote":
                    t.update(
                        sent=560, received=560, traffic={k: 560 for k in t["traffic"]}
                    )
                elif bad == "no_buffer":
                    t["buffers"] = []
                elif bad == "no_delta":
                    t.update(ipc=[summarize(example(1))], buffers=[1200])
                else:
                    x = example(1)
                    x[H] = torch.tensor([0x41574558, 1, row["v"], row["v"] - 1, 0, 1])
                    t.update(ipc=[summarize(x)], buffers=[1248])
            with self.subTest(case=bad), self.assertRaises(ValueError):
                check_wire(*data)

    def test_unmatched_delta(self):
        p = example(3)
        del p["weight" + VAL]
        with self.assertRaises(RuntimeError):
            summarize(p)
