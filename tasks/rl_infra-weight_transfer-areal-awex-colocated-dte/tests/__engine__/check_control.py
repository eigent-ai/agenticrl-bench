import asyncio
import unittest
from unittest.mock import Mock

from areal.v2.weight_update.controller.controller import WeightUpdateController
from peer import GatewayFixture


class Publish(GatewayFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        resp = await self.connect(
            {
                f"{role}{dev}": dict(
                    ip="192.0.2.33",
                    device_id=dev,
                    tp_size=1,
                    pp_size=1,
                    world_size=2 if role == "t" else 1,
                )
                for dev in range(2)
                for role in ("t", "i")
            }
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.pair = self.app.state.registry.get_by_name("p")

    async def test_restore_zero(self):
        self.assertTrue(await self.update(0))
        self.assertEqual(len(self.executions), 4)
        self.assertTrue(await self.update(1))
        self.assertEqual(self.pair.last_version, 1)

    async def test_restore_nonzero_then_replay(self):
        for version in (17, 17, 18, 18):
            self.assertTrue(await self.update(version))
        self.assertCountEqual(
            self.executions, [(n, v) for n in self.reports for v in (17, 18)]
        )
        self.assertEqual(self.pair.last_version, 18)

    async def test_no_rollback(self):
        self.assertTrue(await self.update(15))
        self.assertFalse(await self.update(9))
        self.assertEqual(self.pair.last_version, 15)
        self.assertEqual(len(self.executions), 4)
        self.assertTrue(await self.update(16))

    async def check_malformed(self, value):
        self.assertFalse(await self.update(value))
        self.assertFalse(self.executions)
        self.assertTrue(await self.update(4))

    async def test_fanout_before_waiting(self):
        self.hold.clear()
        first = asyncio.create_task(self.update(8))
        try:
            await asyncio.wait_for(self.joined.wait(), 1.5)
            self.assertNotEqual(self.pair.last_version, 8)
        finally:
            self.hold.set()
            outcome = await first
        self.assertTrue(outcome)
        self.assertCountEqual(self.executions, [(n, 8) for n in self.reports])

    async def concurrent(self, cancel=False, fail=False):
        self.hold.clear()
        if fail:
            self.faults["i1"] = "HTTP"
        a = asyncio.create_task(self.update(2))
        await asyncio.wait_for(self.in_flight.wait(), 1)
        b = asyncio.create_task(self.update(2))
        try:
            await asyncio.sleep(0.07)
            self.assertFalse(b.done(), "duplicate must await terminal result")
            if cancel:
                a.cancel()
        finally:
            self.hold.set()
            result = await asyncio.gather(a, b, return_exceptions=True)
        if not cancel:
            self.assertIs(result[0], not fail)
        self.assertIs(result[1], not fail)
        self.assertCountEqual(self.executions, [(n, 2) for n in self.reports])
        if not fail:
            self.assertTrue(await self.update(3))

    async def test_duplicate_pending(self):
        await self.concurrent()

    async def test_duplicate_shared_error(self):
        await self.concurrent(fail=True)

    async def test_cancel_leading_waiter(self):
        await self.concurrent(cancel=True)

    async def test_competing_update(self):
        self.hold.clear()
        first = asyncio.create_task(self.update(3))
        try:
            await asyncio.wait_for(self.in_flight.wait(), 1)
            self.assertFalse(await asyncio.wait_for(self.update(4), 1))
        finally:
            self.hold.set()
            outcome = await first
        self.assertTrue(outcome)
        self.assertEqual(self.pair.last_version, 3)
        self.assertEqual(len(self.executions), 4)
        self.assertTrue(await self.update(4))

    async def fault(self, name, value):
        self.assertTrue(await self.update(7))
        self.faults[name] = value
        self.assertFalse(await self.update(8))
        self.faults.clear()
        n = len(self.executions)
        self.assertEqual(self.executions.count((name, 8)), 1)
        self.assertEqual(self.pair.last_version, 7)
        for v in (7, 8, 9):
            self.assertFalse(await self.update(v))
        if value == "timeout":
            await asyncio.sleep(0.8)
            self.assertFalse(await self.update(10))
        self.assertEqual(len(self.executions), n)
        self.assertEqual(self.pair.last_version, 7)


def make_fault(name, value):
    async def test(self):
        await self.fault(name, value)

    return test


def malformed(value):
    async def test(self):
        await self.check_malformed(value)

    return test


for i, v in enumerate((-1, "2", 2.0, False, None)):
    setattr(Publish, f"test_version_{i}", malformed(v))
for node in ("i0", "t1"):
    for reason, reply in {
        "http": "HTTP",
        "malformed": "invalid",
        "no_version": {"status": "ok"},
        "negative": {"status": "error", "version": 8},
        "stale": {"status": "ok", "version": 7},
        "type": {"status": "ok", "version": "8"},
        "missing_status": {"version": 8},
    }.items():
        setattr(Publish, f"test_{node}_{reason}", make_fault(node, reply))
Publish.test_late_ack = make_fault("i1", "timeout")


class Controller(unittest.TestCase):
    def test_wrong_commit_response(self):
        ctrl = WeightUpdateController()
        ctrl._pair_name = "p"
        ctrl._session = Mock()
        ctrl._session.post.return_value.json.return_value = {
            "status": "ok",
            "version": 7,
            "duration_ms": 1,
        }
        with self.assertRaises((ValueError, RuntimeError)):
            ctrl.update_weights(8)
