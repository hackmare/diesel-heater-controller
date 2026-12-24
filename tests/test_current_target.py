import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from diesel_heater_controller.schedule import latest_weekly


def daily():
    return {
        "revision": 0,
        "enabled": True,
        "zone": "America/Vancouver",
        "overrideUntil": None,
        "windows": [],
        "entries": [
            {"days": list(range(7)), "time": clock, "targetC": target}
            for clock, target in [
                ("07:00", 25),
                ("01:00", 17),
                ("03:00", 15),
                ("05:00", 18),
                ("00:00", 19),
            ]
        ],
    }


def local(text, zone="America/Vancouver"):
    return datetime.fromisoformat(text).replace(tzinfo=ZoneInfo(zone)).timestamp()


class CurrentTarget(unittest.TestCase):
    def test_current_period(self):
        p = daily()
        for now, expected in [
            ("06:59:59", 18),
            ("07:00", 25),
            ("14:50", 25),
            ("23:59:59", 25),
        ]:
            self.assertEqual(latest_weekly(p, local("2026-12-24T" + now))[1], expected)
        self.assertEqual(latest_weekly(p, local("2026-12-25T00:00"))[1], 19)

    def test_sparse_week(self):
        p = daily()
        p["entries"] = [{"days": [0], "time": "10:00", "targetC": 18}]
        for now in ["2026-12-27T23:00", "2026-12-28T09:59"]:
            self.assertEqual(
                latest_weekly(p, local(now)), (local("2026-12-21T10:00"), 18)
            )

    def test_skipped_minute(self):
        p = daily()
        p["zone"] = "America/New_York"
        p["entries"] = [
            {"days": [6], "time": "02:30", "targetC": 17},
            {"days": [6], "time": "01:00", "targetC": 14},
        ]
        self.assertEqual(latest_weekly(p, local("2025-03-09T04:00", p["zone"]))[1], 14)

    def test_pause_window_and_disabled(self):
        p = daily()
        now = local("2026-12-24T14:50")
        p["enabled"] = False
        self.assertIsNone(latest_weekly(p, now))
        p["enabled"] = True
        p["overrideUntil"] = "2026-12-25T00:00:00Z"
        self.assertIsNone(latest_weekly(p, now))
        p["overrideUntil"] = None
        p["windows"] = [{"days": list(range(7)), "start": "06:00", "end": "12:00"}]
        self.assertIsNone(latest_weekly(p, now))
        self.assertEqual(latest_weekly(p, local("2026-12-24T08:00"))[1], 25)

    def test_repeated_minute(self):
        p = daily()
        p["zone"] = "America/New_York"
        p["entries"] = [{"time": "01:30", "days": [6], "targetC": 16}]
        first = datetime.fromisoformat("2025-11-02T01:30:00-04:00").timestamp()
        second = datetime.fromisoformat("2025-11-02T01:15:00-05:00").timestamp()
        self.assertEqual(latest_weekly(p, second), (first, 16))

    def test_current_target_snapshot_and_profile_replacement(self):
        from unittest.mock import patch

        from diesel_heater_controller.connector import Simulator
        from diesel_heater_controller.core import Heater, Store

        store = Store(":memory:")
        self.addCleanup(store.db.close)
        h = Heater("test", Simulator(), {}, store)
        with patch("time.time", return_value=local("2026-12-24T14:50")):
            h.publish({"state": "running", "mode": "thermostat", "targetC": 21})
            self.assertIsNone(h.snapshot()["weeklyTarget"])
            p = h.schedule.save(daily())
            snapshot = h.snapshot()
            self.assertEqual(snapshot["targetC"], 21)
            self.assertEqual(snapshot["weeklyTarget"]["targetC"], 25)
            self.assertEqual(
                datetime.fromisoformat(
                    snapshot["weeklyTarget"]["effectiveAt"]
                ).timestamp(),
                local("2026-12-24T07:00"),
            )
            p["entries"][0]["targetC"] = 23
            h.schedule.save(p)
            self.assertEqual(h.snapshot()["weeklyTarget"]["targetC"], 23)


class SaveCurrent(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from unittest.mock import patch

        from diesel_heater_controller.connector import Simulator
        from diesel_heater_controller.core import Heater, Store

        self.now = local("2026-12-24T14:50")
        clock = patch("time.time", return_value=self.now)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        store = Store(":memory:")
        self.addCleanup(store.db.close)
        self.h = Heater("test", Simulator(), {}, store)
        self.schedule = self.h.schedule
        self.h.driver.data.update(state="running", mode="thermostat", targetC=21)
        self.h.publish(self.h.driver.data)

        async def apply(op, value):
            self.h.driver.writes.append((op, value))
            self.h.driver.data["targetC"] = value
            self.h.publish(self.h.driver.data)

        self.h.driver.apply = apply

    async def test_save_then_midnight(self):
        self.schedule.save(daily())
        await self.schedule.tick(self.now)
        await self.schedule.tick(self.now + 1)
        self.assertEqual(self.h.driver.writes, [("setTargetC", 25)])
        midnight = local("2026-12-25T00:00")
        self.clock.return_value = midnight
        await self.schedule.tick(midnight)
        self.assertEqual(self.h.driver.writes, [("setTargetC", 25), ("setTargetC", 19)])

    async def test_newer_manual_command(self):
        self.schedule.save(daily())
        await self.h.command(
            {
                "requestId": "manual",
                "operation": "setTargetC",
                "value": 20,
                "expiresAt": "2026-12-25T00:00:00Z",
            }
        )
        await self.schedule.tick(self.now + 1)
        self.assertEqual(self.h.driver.writes, [("setTargetC", 20)])

    async def test_no_start_or_mode_change(self):
        for i, state in enumerate(["off", "cooling", "standby", "running"]):
            self.h.publish(
                {
                    "state": state,
                    "mode": "gear" if state == "running" else "thermostat",
                    "targetC": 21,
                }
            )
            self.schedule.save({**daily(), "revision": i})
            await self.schedule.tick(self.now + 1)
        self.assertFalse(self.h.driver.writes)

    async def test_disconnect_and_expiry(self):
        p = self.schedule.save(daily())
        self.h.publish(None)
        self.h.publish(self.h.driver.data)
        await self.schedule.tick(self.now + 1)
        self.schedule.save(p)
        await self.schedule.tick(self.now + 61)
        self.assertFalse(self.h.driver.writes)
