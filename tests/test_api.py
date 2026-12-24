import asyncio
import unittest
from datetime import datetime, timedelta, timezone

from aiohttp.test_utils import TestClient, TestServer

from diesel_heater_controller.api import application
from diesel_heater_controller.connector import Simulator
from diesel_heater_controller.core import Heater, Store


def cmd(key="a", op="setTargetC", v=20, seconds=20):
    return dict(
        requestId=key,
        operation=op,
        value=v,
        expiresAt=(datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(),
    )


class API(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = Store(":memory:")
        self.h = Heater("demo", Simulator(), {}, self.db)
        self.token = "a" * 40
        self.auth = {"Authorization": "Bearer " + self.token}
        self.client = TestClient(
            TestServer(application({"demo": self.h}, self.db, self.token))
        )
        await self.client.start_server()
        await asyncio.wait_for(self.h.changed.wait(), 1)

    async def asyncTearDown(self):
        await self.client.close()

    async def test_round_trip(self):
        c = self.client
        self.assertEqual((await c.get("/v1/heaters")).status, 401)
        ws = await c.ws_connect("/v1/events", headers=self.auth)
        path = "/v1/heaters/demo/commands"
        payload = cmd()
        for _ in range(2):
            r = await c.post(path, json=payload, headers=self.auth)
            self.assertEqual((await r.json())["status"], "verified")
        self.assertEqual(len(self.h.driver.writes), 1)
        self.assertEqual(
            (await c.post(path, json=cmd(v=21), headers=self.auth)).status, 409
        )
        self.assertEqual((await ws.receive_json())["data"]["status"], "pending")
        self.assertEqual(
            (await (await c.get("/v1/commands/a", headers=self.auth)).json())["status"],
            "verified",
        )
        self.assertEqual(
            (await (await c.get("/v1/heaters/demo", headers=self.auth)).json())[
                "state"
            ],
            "off",
        )
        await ws.close()

    async def test_reject(self):
        for item in [
            cmd("x", v=True),
            cmd("y", seconds=-1),
            cmd("z", "setGear", 4),
            cmd("p", v=999),
        ]:
            self.assertEqual((await self.h.command(item))["status"], "rejected")
        self.h.publish(None)
        self.assertEqual((await self.h.command(cmd()))["status"], "rejected")
        self.assertFalse(self.h.driver.writes)

    async def test_link_loss(self):
        async def lose(*args):
            self.h.publish(None)

        self.h.driver.apply = lose
        self.assertEqual((await self.h.command(cmd()))["status"], "unknown")

    async def test_scheduler(self):
        from unittest.mock import patch

        path = "/v1/heaters/demo/profile"
        p = await (await self.client.get(path, headers=self.auth)).json()
        start = datetime.now(timezone.utc) + timedelta(seconds=1)
        p.update(
            enabled=True,
            entries=[
                dict(at=(start + timedelta(seconds=i)).isoformat(), targetC=v)
                for i, v in [(0, 15), (1, 20)]
            ],
        )
        # Advance only the scheduler clock. The real background worker must
        # process each change before we allow the next one to become due.
        with (
            patch("diesel_heater_controller.schedule.time") as clock,
            patch("diesel_heater_controller.schedule.available_timezones") as scan,
        ):
            clock.time.return_value = start.timestamp() - 1
            self.assertEqual(
                (await self.client.put(path, json=p, headers=self.auth)).status, 200
            )
            self.assertEqual(
                (await self.client.put(path, json=p, headers=self.auth)).status, 409
            )
            scan.assert_not_called()
            for i, target in enumerate((15, 20)):
                clock.time.return_value = start.timestamp() + i
                async with asyncio.timeout(5):
                    while self.h.data.get("targetC") != target:
                        await asyncio.sleep(0.01)
        self.assertEqual(self.h.driver.writes, [("setTargetC", 15), ("setTargetC", 20)])
