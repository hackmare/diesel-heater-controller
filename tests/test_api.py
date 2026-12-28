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

    async def test_maintenance(self):
        path = "/v1/heaters/demo/maintenance"
        req = {
            "action": "begin",
            "observedAt": self.h.data["observedAt"],
            "revision": 0,
            "onSite": True,
            "minutes": 1,
            "previousGear": 4,
        }
        self.assertEqual((await self.client.put(path, json=req)).status, 401)

        async def send(**changes):
            return await self.client.put(
                path, json={**req, **changes}, headers=self.auth
            )

        self.assertEqual((await send(onSite=False)).status, 400)
        self.assertEqual((await send()).status, 400)
        self.h.driver.data.update(state="running", mode="gear", gear=4)
        self.h.publish(self.h.driver.data)
        self.assertEqual((await send(observedAt="2000-01-01T00:00:00Z")).status, 400)
        self.assertEqual((await send(minutes=0)).status, 400)
        self.assertEqual((await send(minutes=21)).status, 400)
        self.assertEqual((await send(previousGear=2)).status, 400)
        self.assertFalse(self.h.driver.writes)
        self.assertEqual((await send()).status, 200)
        self.assertEqual((await send()).status, 409)
        self.assertEqual(self.h.data["gear"], 10)
        result = await self.h.maintenance.action(
            {"action": "end", "revision": 2, "onSite": True}
        )
        self.assertEqual(result["phase"], "idle")
        self.assertIsNone(result["lastCleanedAt"])
        self.assertEqual(self.h.driver.writes, [("setGear", 10), ("setGear", 4)])

    def thermostat_cleaning_request(self):
        self.h.driver.data.update(
            state="running",
            mode="thermostat",
            gear=None,
            targetC=21,
            autoStartStop=True,
        )
        self.h.publish(self.h.driver.data)
        return {
            "action": "begin",
            "observedAt": self.h.data["observedAt"],
            "revision": self.h.maintenance.snapshot()["revision"],
            "onSite": True,
            "minutes": 1,
            "previousGear": None,
            "previousMode": "thermostat",
            "previousTargetC": 21,
            "previousAutoStartStop": True,
        }

    async def test_thermostat_cleaning_restores_mode_target_and_auto_start(self):
        self.h.schedule.save({**self.h.schedule.profile, "enabled": True})
        request = self.thermostat_cleaning_request()
        driver = self.h.driver
        apply = driver.apply

        async def changed_settings(op, value):
            await apply(op, value)
            # Exercise hardware that changes the stored target/flag on mode return.
            if op == "setMode" and value == "thermostat":
                driver.data.update(targetC=17, autoStartStop=False)

        driver.apply = changed_settings
        path = "/v1/heaters/demo/maintenance"
        response = await self.client.put(path, json=request, headers=self.auth)
        self.assertEqual(response.status, 200)
        cycle = await response.json()
        self.assertTrue(cycle["thermostatStart"])
        self.assertEqual(cycle["previousMode"], "thermostat")
        self.assertEqual(self.h.data["gear"], 10)
        self.h.maintenance.deadline = 0
        await self.h.maintenance.tick()
        self.assertEqual(self.h.maintenance.snapshot()["phase"], "finished")
        self.assertEqual(self.h.data["mode"], "thermostat")
        self.assertEqual(self.h.data["targetC"], 21)
        self.assertTrue(self.h.data["autoStartStop"])
        self.assertEqual(
            driver.writes,
            [
                ("setMode", "gear"),
                ("setGear", 10),
                ("setMode", "thermostat"),
                ("setTargetC", 21),
                ("setAutoStartStop", True),
            ],
        )
        self.assertIsNone(self.h.maintenance.snapshot()["lastCleanedAt"])
        self.assertIsNone(self.h.schedule.manual_at)

    async def test_thermostat_cleaning_early_end_and_stale_target(self):
        request = self.thermostat_cleaning_request()
        path = "/v1/heaters/demo/maintenance"
        stale = await self.client.put(
            path, json={**request, "previousTargetC": 20}, headers=self.auth
        )
        self.assertEqual(stale.status, 400)
        self.assertFalse(self.h.driver.writes)
        await self.h.maintenance.action(request)
        result = await self.h.maintenance.action(
            {"action": "end", "revision": 2, "onSite": True}
        )
        self.assertEqual(result["phase"], "idle")
        self.assertEqual(self.h.data["mode"], "thermostat")
        self.assertEqual(
            self.h.driver.writes,
            [
                ("setMode", "gear"),
                ("setGear", 10),
                ("setMode", "thermostat"),
            ],
        )

    async def test_thermostat_cleaning_connection_failure_requires_physical_check(self):
        from diesel_heater_controller.core import Conflict

        request = self.thermostat_cleaning_request()
        driver = self.h.driver
        apply = driver.apply

        async def fail_after_mode(op, value):
            if op == "setGear":
                raise ConnectionError("simulated")
            await apply(op, value)

        driver.apply = fail_after_mode
        with self.assertRaises(Conflict):
            await self.h.maintenance.action(request)
        self.assertEqual(self.h.maintenance.snapshot()["phase"], "check")
        self.assertEqual(self.h.maintenance.snapshot()["previousMode"], "thermostat")
        self.assertEqual(driver.writes, [("setMode", "gear")])
        await self.h.maintenance.tick()
        self.assertEqual(driver.writes, [("setMode", "gear")])

    def off_cleaning_request(self):
        self.h.driver.data.update(state="off", mode=None, gear=None)
        self.h.publish(self.h.driver.data)
        return {
            "action": "begin",
            "onSite": True,
            "revision": self.h.maintenance.snapshot()["revision"],
            "minutes": 1,
            "previousGear": None,
            "previousState": "off",
            "observedAt": self.h.data["observedAt"],
        }

    async def test_cleaning_from_off_warms_restores_and_waits_for_cooldown(self):
        request = self.off_cleaning_request()
        driver = self.h.driver
        apply = driver.apply

        async def cooldown(op, value):
            if op == "stop":
                driver.writes.append((op, value))
                driver.data.update(state="cooling", mode=None, gear=None)
                driver.wake.set()
            else:
                await apply(op, value)

        driver.apply = cooldown
        m = self.h.maintenance
        self.assertTrue((await m.action(request))["offStart"])
        self.assertEqual(m.snapshot()["phase"], "warming")
        await m.tick()
        self.assertTrue(m.snapshot()["warmupStartedAt"])
        self.assertGreaterEqual(m.snapshot()["remainingSeconds"], 299)
        self.assertEqual(driver.writes, [("start", True)])
        await m.tick()
        self.assertEqual(driver.writes, [("start", True)])
        m.deadline = 0
        await m.tick()
        self.assertEqual(self.h.data["gear"], 10)
        self.assertEqual(m.snapshot()["phase"], "running")
        self.assertGreaterEqual(m.snapshot()["remainingSeconds"], 59)
        m.deadline = 0
        await m.tick()
        self.assertEqual(m.snapshot()["phase"], "cooling")
        self.assertEqual(
            driver.writes,
            [
                ("start", True),
                ("setMode", "gear"),
                ("setGear", 10),
                ("setMode", "thermostat"),
                ("stop", True),
            ],
        )
        self.assertIsNone(m.snapshot()["lastCleanedAt"])
        driver.data.update(state="off")
        self.h.publish(driver.data)
        await m.tick()
        self.assertEqual(m.snapshot()["phase"], "finished")
        self.assertTrue(m.snapshot()["returnOff"])
        self.assertEqual(self.h.data["state"], "off")

    async def test_cleaning_from_off_waits_for_ignition_before_warmup(self):
        request = self.off_cleaning_request()
        driver = self.h.driver
        apply = driver.apply

        async def ignition(op, value):
            await apply(op, value)
            if op == "start":
                driver.data.update(state="starting")

        driver.apply = ignition
        m = self.h.maintenance
        await m.action(request)
        await m.tick()
        self.assertNotIn("warmupStartedAt", m.snapshot())
        self.assertEqual(driver.writes, [("start", True)])
        driver.data.update(state="running")
        self.h.publish(driver.data)
        await m.tick()
        self.assertIn("warmupStartedAt", m.snapshot())
        self.assertGreaterEqual(m.snapshot()["remainingSeconds"], 299)
        self.assertEqual(driver.writes, [("start", True)])

    async def test_startup_timeout_requests_stop_without_high_power(self):
        request = self.off_cleaning_request()
        driver = self.h.driver
        apply = driver.apply

        async def ignition(op, value):
            await apply(op, value)
            if op == "start":
                driver.data.update(state="starting")

        driver.apply = ignition
        m = self.h.maintenance
        await m.action(request)
        await m.tick()
        m.deadline = 0
        await m.tick()
        self.assertEqual(self.h.data["state"], "off")
        self.assertEqual(m.snapshot()["phase"], "check")
        self.assertIn("did not reach", m.snapshot()["issue"])
        self.assertEqual(driver.writes, [("start", True), ("stop", True)])

    async def test_scheduled_stop_interrupts_warmup(self):
        request = self.off_cleaning_request()
        due = datetime.now(timezone.utc) + timedelta(seconds=2)
        self.h.schedule.save(
            {
                **self.h.schedule.profile,
                "enabled": True,
                "zone": "UTC",
                "entries": [{"at": due.isoformat(), "action": "stop"}],
            }
        )
        m = self.h.maintenance
        await m.action(request)
        await m.tick()
        await asyncio.sleep(2.3)
        await self.h.schedule.tick(due.timestamp() + 0.3)
        self.assertEqual(self.h.data["state"], "off")
        self.assertEqual(m.snapshot()["phase"], "check")
        self.assertEqual(self.h.driver.writes, [("start", True), ("stop", True)])
        await m.tick()
        self.assertEqual(self.h.driver.writes, [("start", True), ("stop", True)])

    async def test_cancel_warmup_stops_without_high_power(self):
        request = self.off_cleaning_request()
        m = self.h.maintenance
        await m.action(request)
        await m.tick()
        await m.action(
            {"action": "end", "revision": m.snapshot()["revision"], "onSite": True}
        )
        self.assertEqual(self.h.data["state"], "off")
        self.assertEqual(m.snapshot()["phase"], "idle")
        self.assertEqual(self.h.driver.writes, [("start", True), ("stop", True)])
        self.assertIsNone(m.snapshot()["lastCleanedAt"])

    async def test_warmup_disconnect_does_not_send_high_power(self):
        request = self.off_cleaning_request()
        m = self.h.maintenance
        await m.action(request)
        await m.tick()
        self.h.publish(None)
        await m.tick()
        self.assertEqual(m.snapshot()["phase"], "check")
        self.assertEqual(self.h.driver.writes, [("start", True)])

    async def test_cleaning_from_off_restores_default_gear_before_stop(self):
        request = self.off_cleaning_request()
        driver = self.h.driver
        apply = driver.apply

        async def gear_start(op, value):
            await apply(op, value)
            if op == "start":
                driver.data.update(mode="gear", gear=3)

        driver.apply = gear_start
        m = self.h.maintenance
        await m.action(request)
        await m.tick()
        self.assertEqual(m.snapshot()["previousGear"], 3)
        m.deadline = 0
        await m.tick()
        m.deadline = 0
        await m.tick()
        self.assertEqual(
            driver.writes,
            [
                ("start", True),
                ("setGear", 10),
                ("setGear", 3),
                ("stop", True),
            ],
        )
        self.assertEqual(m.snapshot()["phase"], "finished")

    async def test_cleaning_resumes_a_temperature_change_due_during_run(self):
        request = self.thermostat_cleaning_request()
        due = datetime.now(timezone.utc) + timedelta(seconds=2)
        profile = self.h.schedule.save(
            {
                **self.h.schedule.profile,
                "enabled": True,
                "zone": "UTC",
                "entries": [{"at": due.isoformat(), "targetC": 23}],
            }
        )
        previous_profile = self.h.schedule.profiles.active
        await self.h.maintenance.action(request)
        await asyncio.sleep(2.3)
        await self.h.schedule.tick(due.timestamp() + 0.3)
        self.assertEqual(self.h.data["gear"], 10)
        self.assertNotIn(("setTargetC", 23), self.h.driver.writes)
        self.h.maintenance.deadline = 0
        await self.h.maintenance.tick()
        result = self.h.maintenance.snapshot()
        self.assertEqual(result["phase"], "finished")
        self.assertEqual(result["restoredTargetC"], 23)
        self.assertTrue(result["restoredScheduleEnabled"])
        self.assertEqual(self.h.data["mode"], "thermostat")
        self.assertEqual(self.h.data["targetC"], 23)
        self.assertEqual(self.h.schedule.profile, profile)
        self.assertEqual(self.h.schedule.profiles.active, previous_profile)
        self.assertIsNone(self.h.schedule.manual_at)

    async def test_scheduled_stop_interrupts_thermostat_cleaning(self):
        request = self.thermostat_cleaning_request()
        due = datetime.now(timezone.utc) + timedelta(seconds=2)
        self.h.schedule.save(
            {
                **self.h.schedule.profile,
                "enabled": True,
                "zone": "UTC",
                "entries": [{"at": due.isoformat(), "action": "stop"}],
            }
        )
        await self.h.maintenance.action(request)
        await asyncio.sleep(2.3)
        await self.h.schedule.tick(due.timestamp() + 0.3)
        self.assertIn(self.h.data["state"], ("off", "cooling"))
        self.assertEqual(self.h.maintenance.snapshot()["phase"], "check")
        writes = self.h.driver.writes[:]
        await self.h.maintenance.tick()
        self.assertEqual(self.h.driver.writes, writes)

    async def test_cleaning_preserves_manual_hold_when_no_schedule_change_is_due(self):
        self.thermostat_cleaning_request()
        self.h.schedule.save(
            {
                **self.h.schedule.profile,
                "enabled": True,
                "zone": "UTC",
                "entries": [{"days": list(range(7)), "time": "00:00", "targetC": 25}],
            }
        )
        await self.h.command(cmd("manual-before-clean", v=21))
        manual_at = self.h.schedule.manual_at
        request = self.thermostat_cleaning_request()
        await self.h.maintenance.action(request)
        await self.h.maintenance.action(
            {"action": "end", "revision": 2, "onSite": True}
        )
        self.assertEqual(self.h.data["targetC"], 21)
        self.assertEqual(self.h.schedule.manual_at, manual_at)

    async def test_cleaning_resumes_newly_activated_profile(self):
        request = self.thermostat_cleaning_request()
        library = self.h.schedule.profiles
        library.update(
            {
                "name": "Weekend",
                "action": "create",
                "revision": library.revision,
                "profile": {
                    **self.h.schedule.profile,
                    "enabled": True,
                    "zone": "UTC",
                    "entries": [
                        {"days": list(range(7)), "time": "00:00", "targetC": 24}
                    ],
                },
                "calendar": [],
            }
        )
        await self.h.maintenance.action(request)
        library.update(
            {"name": "Weekend", "action": "activate", "revision": library.revision}
        )
        await self.h.maintenance.action(
            {"action": "end", "revision": 2, "onSite": True}
        )
        self.assertEqual(library.active, "Weekend")
        self.assertEqual(self.h.data["targetC"], 24)
        self.assertTrue(self.h.schedule.profile["enabled"])

    async def test_timed_restore(self):
        m = self.h.maintenance
        self.h.driver.data.update(state="running", mode="gear", gear=3)
        self.h.publish(self.h.driver.data)
        await m.action(
            {
                "action": "begin",
                "observedAt": self.h.data["observedAt"],
                "revision": 0,
                "onSite": True,
                "minutes": 2,
                "previousGear": 3,
            }
        )
        await m.tick()
        self.assertEqual(self.h.data["gear"], 10)
        m.deadline = 0
        await m.tick()
        self.assertEqual(self.h.data["gear"], 3)
        self.assertEqual(m.snapshot()["phase"], "finished")
        self.assertIsNone(m.snapshot()["lastCleanedAt"])
        done = await m.action({"action": "complete", "onSite": True, "revision": 4})
        self.assertIsNotNone(done["lastCleanedAt"])
        self.assertEqual(done["runningSeconds"], 0)

    async def test_interruption(self):
        self.h.driver.data.update(state="running", mode="gear", gear=2)
        self.h.publish(self.h.driver.data)
        m = self.h.maintenance
        await m.action(
            {
                "action": "begin",
                "observedAt": self.h.data["observedAt"],
                "revision": 0,
                "onSite": True,
                "minutes": 2,
                "previousGear": 2,
            }
        )
        self.h.publish(None)
        await m.tick()
        self.assertEqual(m.snapshot()["phase"], "check")
        self.assertIsNone(m.snapshot()["lastCleanedAt"])
        self.assertEqual(self.h.driver.writes, [("setGear", 10)])

    async def test_override(self):
        self.h.driver.data.update(state="running", mode="gear", gear=2)
        self.h.publish(self.h.driver.data)
        m = self.h.maintenance
        await m.action(
            {
                "action": "begin",
                "observedAt": self.h.data["observedAt"],
                "revision": 0,
                "onSite": True,
                "minutes": 2,
                "previousGear": 2,
            }
        )
        self.h.publish({"state": "running", "mode": "gear", "gear": 1})
        await m.tick()
        self.assertEqual(m.snapshot()["phase"], "check")
        self.assertIsNone(m.snapshot()["lastCleanedAt"])
        self.assertEqual(self.h.driver.writes, [("setGear", 10)])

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


class ProfileLibraryAPI(unittest.IsolatedAsyncioTestCase):
    async def test_profile_api(self):
        store = Store(":memory:")
        h = Heater("demo", Simulator(), {}, store)
        token = "b" * 40
        headers = {"Authorization": "Bearer " + token}
        async with TestClient(
            TestServer(application({"demo": h}, store, token))
        ) as client:
            path = "/v1/heaters/demo/profiles"
            self.assertEqual((await client.get(path)).status, 401)
            data = await (await client.get(path, headers=headers)).json()
            self.assertEqual(data["active"], "Default")
            cmd = {
                "revision": data["revision"],
                "action": "create",
                "name": "Away",
                "calendar": [{"days": [1, 2], "time": "07:00"}],
                "profile": data["items"][0]["profile"],
            }
            self.assertEqual((await client.put(path, json=cmd)).status, 401)
            saved = await (await client.put(path, headers=headers, json=cmd)).json()
            self.assertEqual(len(saved["items"]), 2)
            self.assertEqual(saved["active"], "Default")
            self.assertEqual(
                (await client.put(path, json=cmd, headers=headers)).status, 409
            )
            change = {
                "revision": saved["revision"],
                "action": "activate",
                "name": "Away",
            }
            selected = await (
                await client.put(path, json=change, headers=headers)
            ).json()
            self.assertEqual(selected["active"], "Away")
            self.assertEqual(
                (await (await client.get(path[:-1], headers=headers)).json()),
                selected["items"][1]["profile"],
            )
            self.assertFalse(h.driver.writes)
