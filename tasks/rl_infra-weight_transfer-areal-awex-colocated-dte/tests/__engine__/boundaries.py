"""Owner probes: use actual worker spec assembly and /connect with loopback HTTP workers."""

from types import SimpleNamespace
import os
import unittest
from unittest.mock import patch

from peer import GatewayFixture
from areal.infra.scheduler.ray import RayWorkerProcessLauncher


class Boundary(GatewayFixture):
    async def link(self, world, pp, ep):
        reports = {
            f"t{i}": dict(
                ip="192.0.2.101",
                device_id=i,
                world_size=world,
                global_rank=i,
                tp_size=1,
                dp_size=world // pp,
                cp_size=1,
                pp_size=pp,
                ep_size=ep,
            )
            for i in range(world)
        }
        reports["i0"] = dict(
            ip="192.0.2.101",
            device_id=0,
            device_ids=list(range(world)),
            tp_size=world,
            pp_size=1,
            world_size=world,
            dp_size=1,
            ep_size=1,
        )
        reply = await self.connect(reports)
        count = sum(map(len, self.init.values()))
        print(
            f"BOUNDARY world={world} pp={pp} ep={ep} status={reply.status_code} init={count}"
        )
        if world % (pp * ep):
            self.assertTrue(
                400 <= reply.status_code < 500 and count == 0,
                "inconsistent topology dispatched",
            )
        else:
            self.assertEqual((reply.status_code, count), (200, world + 1))

    async def test_valid(self):
        await self.link(2, 1, 1)

    async def test_impossible_four(self):
        await self.link(4, 1, 3)

    async def test_impossible_two(self):
        await self.link(2, 2, 2)


class Launch(unittest.TestCase):
    def spec(self, ids, mask):
        owner = SimpleNamespace(
            device_control_env_var="CUDA_VISIBLE_DEVICES",
            ray_device_resource="GPU",
            env_vars={},
        )
        cls = RayWorkerProcessLauncher.__ray_metadata__.modified_class
        with (
            patch("areal.infra.scheduler.ray.ray.get_runtime_context") as ctx,
            patch.dict(os.environ, CUDA_VISIBLE_DEVICES=mask),
        ):
            ctx.return_value.get_accelerator_ids.return_value = {"GPU": ids}
            visible = cls._get_visible_devices(owner)
            cmd = cls._build_worker_spec(
                owner,
                "rollout-guard",
                0,
                visible,
                None,
                "e",
                "t",
                "nfs",
                "/tmp",
                "",
                None,
            )
            child = cmd["env"]["CUDA_VISIBLE_DEVICES"]
            print(f"BOUNDARY ray={ids} mask={mask} child_mask={child}")
            return child

    def test_valid(self):
        self.assertEqual(self.spec(["2", "7"], "7,2"), "7,2")
        self.assertEqual(self.spec(["0", "1"], "7,2"), "7,2")

    def test_conflict(self):
        with self.assertRaises((ValueError, RuntimeError)):
            self.spec(["6", "4"], "7,2")


if __name__ == "__main__":
    unittest.main(verbosity=2)
