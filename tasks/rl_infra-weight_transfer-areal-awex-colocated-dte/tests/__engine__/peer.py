"""Real HTTP worker boundary on loopback; no engine/kernel emulation in the grader."""

import asyncio
import unittest
from unittest.mock import patch

from aiohttp import web
import httpx

from areal.v2.weight_update.gateway import app as gateway
from areal.v2.weight_update.gateway.config import WeightUpdateConfig


class GatewayFixture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.reports = {}
        self.init = {}
        self.executions = []
        self.hold = asyncio.Event()
        self.hold.set()
        self.in_flight = asyncio.Event()
        self.faults = {}
        self.joined = asyncio.Event()
        self.config = WeightUpdateConfig(update_timeout_s=2, init_timeout_s=2)
        self.app = gateway.create_app(self.config)
        app = web.Application()
        app.router.add_route("*", "/{worker}/awex/{rpc}", self.worker)
        runner = web.AppRunner(app, shutdown_timeout=1)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        self.base = f"http://127.0.0.1:{runner.addresses[0][1]}"
        self.enterContext(
            patch.object(gateway, "_ensure_meta_server", return_value="127.0.0.1:2000")
        )
        await self.enterAsyncContext(self.app.router.lifespan_context(self.app))
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app),
                base_url="http://grader",
                headers={"Authorization": "Bearer " + self.config.admin_api_key},
            )
        )
        self.addCleanup(self.hold.set)

    async def worker(self, request):
        name, rpc = request.match_info["worker"], request.match_info["rpc"]
        if rpc == "report_parallelism":
            return web.json_response(self.reports[name])
        data = await request.json()
        if rpc == "init_colocate_weight_update":
            self.init.setdefault(name, []).append(data)
            return web.json_response({"status": "ok"})
        if rpc != "execute_colocate_weight_update":
            raise web.HTTPNotFound()
        version = data["version"]
        self.executions.append((name, version))
        self.in_flight.set()
        if len(self.executions) >= len(self.reports):
            self.joined.set()
        await self.hold.wait()
        if name in self.faults:
            body = self.faults[name]
            if body == "timeout":
                await asyncio.sleep(2.6)
            elif body == "HTTP":
                return web.json_response({"error": "injected"}, status=500)
            elif body == "invalid":
                return web.Response(text="not JSON")
            else:
                return web.json_response(body)
        return web.json_response(
            {"status": "success" if name[0] == "t" else "ok", "version": version}
        )

    async def connect(self, reports, order=None):
        self.reports = reports
        order = order or list(reports)

        def urls(prefix):
            return [f"{self.base}/{x}" for x in order if x.startswith(prefix)]

        return await asyncio.wait_for(
            self.client.post(
                "/connect",
                json={
                    "pair_name": "p",
                    "train_worker_urls": urls("t"),
                    "inference_worker_urls": urls("i"),
                    "mode": "awex",
                    "colocate": True,
                },
            ),
            5,
        )

    async def update(self, v):
        r = await asyncio.wait_for(
            self.client.post("/update_weights", json={"pair_name": "p", "version": v}),
            5,
        )
        if 400 <= r.status_code < 500:
            return False
        self.assertEqual(r.status_code, 200, r.text)
        obj = r.json()
        self.assertIn(obj["status"], ("ok", "error"))
        if obj["status"] == "ok":
            self.assertIs(type(obj["version"]), int)
            self.assertEqual(obj["version"], v)
            return True
        return False
