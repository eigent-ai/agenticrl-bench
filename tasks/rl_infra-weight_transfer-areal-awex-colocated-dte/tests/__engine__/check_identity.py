import unittest
from unittest.mock import patch
import os
from types import SimpleNamespace

from areal.infra.scheduler.colocation import canonical_colocated_gpu_slots
from areal.engine.awex.utils import resolve_physical_gpu_id
from areal.v2.inference_service.sglang.launch_server import (
    unmask_gpus_for_awex_colocate,
)
from peer import GatewayFixture


class Physical(unittest.TestCase):
    def test_distinct_hosts_can_repeat(self):
        devices = [("n2", ["3", "9"]), ("n1", ["3", "9"]), ("n3", ["0", "7"])]
        seq = canonical_colocated_gpu_slots(devices)
        self.assertEqual(
            [(s.host, s.local_rank, s.device_id) for s in seq],
            [
                ("n3", 0, 0),
                ("n3", 1, 7),
                ("n1", 0, 3),
                ("n1", 1, 9),
                ("n2", 0, 3),
                ("n2", 1, 9),
            ],
        )

    def test_physical_masks(self):
        for mask, rank, device in [("6", 0, 6), ("5,2", 1, 2), ("4,7", 0, 4)]:
            with patch.dict(os.environ, CUDA_VISIBLE_DEVICES=mask):
                self.assertEqual(resolve_physical_gpu_id(rank), device)

    def test_invalid_slots(self):
        for devs in (["-2", "-1"], ["1", "1"], [], ["GPU-a"]):
            with self.assertRaises(ValueError):
                canonical_colocated_gpu_slots([("node", devs)])

    def test_duplicate_across_groups(self):
        with self.assertRaises(ValueError):
            canonical_colocated_gpu_slots([("node", ["5", "4"]), ("node", ["6", "5"])])

    def test_launcher_preserves_actual_devices(self):
        for ids in ((4, 5), (7, 3), (1, 6)):
            with patch.dict(os.environ, CUDA_VISIBLE_DEVICES=",".join(map(str, ids))):
                spec = SimpleNamespace(
                    base_gpu_id=0, gpu_id_step=1, tp_size=2, pp_size=1
                )
                unmask_gpus_for_awex_colocate(spec)
                actual = tuple(
                    resolve_physical_gpu_id(spec.base_gpu_id + i * spec.gpu_id_step)
                    for i in range(2)
                )
                self.assertEqual(actual, ids)


class Topology(GatewayFixture):
    async def check_layout(self, placement, explicit=True, broken=None):
        reports = {}
        wants = {}
        pairs = sum(len(devs) for _, devs in placement)
        rank = 0
        for i, (host, devices) in sorted(
            enumerate(placement), key=lambda x: (x[1][1][0], x[1][0])
        ):
            width = len(devices)
            info = dict(
                ip=host,
                device_id=devices[0],
                tp_size=width,
                pp_size=1,
                world_size=width,
            )
            if explicit:
                info["device_ids"] = list(devices)
            name = f"i{i}"
            reports[name] = info
            wants[name] = rank
            for n, dev in enumerate(devices):
                worker = f"t{i}r{n}"
                reports[worker] = dict(
                    ip=host, device_id=dev, tp_size=1, pp_size=1, world_size=pairs
                )
                wants[worker] = pairs + rank
                rank += 1
        if broken:
            reports["i0"].update(broken)
        response = await self.connect(reports, order=list(reversed(reports)))
        if broken:
            self.assertFalse(self.init, "bad topology reached the worker init boundary")
            self.assertIn(response.status_code, range(400, 500))
            return
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(set(self.init), set(wants))
        for worker, payloads in self.init.items():
            self.assertEqual(len(payloads), 1)
            self.assertEqual(payloads[0]["transfer_rank"], wants[worker])
            self.assertEqual(payloads[0]["num_engines"], len(placement))

    async def test_sparse(self):
        await self.check_layout([("192.0.2.31", [4, 1])])

    async def test_two_hosts(self):
        await self.check_layout(
            [
                ("192.0.2.11", [6, 1]),
                ("192.0.2.10", [6, 7]),
                ("192.0.2.11", [3, 4]),
                ("192.0.2.10", [3, 5]),
            ]
        )

    async def test_legacy(self):
        await self.check_layout(
            [("192.0.2.42", [6, 7]), ("192.0.2.42", [2, 3])], explicit=False
        )

    async def test_legacy_single(self):
        await self.check_layout([("192.0.2.3", [4]), ("192.0.2.3", [0])])

    async def test_cross_server_conflict(self):
        await self.check_layout(
            [("192.0.2.41", [0, 1]), ("192.0.2.41", [2, 3])],
            broken={"device_ids": [0, 3]},
        )


def invalid_report(broken):
    async def test(self):
        await self.check_layout([("192.0.2.1", [0, 1])], broken=broken)

    return test


for j, devs in enumerate(
    ([0], [0, 0], [1, 0], [0, 2], [0, -1], [0, "1"], [0, True], None)
):
    setattr(Topology, f"test_invalid_list_{j}", invalid_report({"device_ids": devs}))
