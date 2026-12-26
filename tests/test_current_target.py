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

    async def manual(self, value):
        return await self.h.command(
            {
                "requestId": "manual_change",
                "operation": "setTargetC",
                "value": value,
                "expiresAt": "2026-12-26T00:00:00Z",
            }
        )

    async def test_manual_then_save_then_panel_then_midnight(self):
        await self.manual(20)
        self.clock.return_value = self.now + 1
        self.schedule.save(daily())
        await self.schedule.tick(self.now + 1)
        self.assertEqual(self.h.data["targetC"], 25)
        self.clock.return_value = self.now + 2
        self.schedule.save(self.schedule.profile)
        self.h.publish(dict(self.h.data, targetC=22))
        await self.schedule.tick(self.now + 3)
        self.assertEqual(self.h.data["targetC"], 22)
        self.clock.return_value = midnight = local("2026-12-25T00:00")
        await self.schedule.tick(midnight)
        self.assertEqual(self.h.data["targetC"], 19)

    async def test_manual_during_due_minute_survives_reconnect_and_restart(self):
        from diesel_heater_controller.core import Heater

        self.schedule.save(daily())
        midnight = local("2026-12-25T00:00")
        self.clock.return_value = midnight + 3
        self.assertEqual((await self.manual(21))["reason"], "already set")
        self.h.publish(None)
        self.h.publish(self.h.driver.data)
        await self.schedule.tick(midnight + 4)
        self.h = Heater("test", self.h.driver, {}, self.h.store)
        self.h.publish(self.h.driver.data)
        await self.h.schedule.tick(midnight + 5)
        self.assertFalse(self.h.driver.writes)
        self.clock.return_value = midnight + 3600
        await self.h.schedule.tick(midnight + 3600)
        self.assertEqual(self.h.driver.writes, [("setTargetC", 17)])

    async def test_rejected_manual_does_not_cancel_save(self):
        self.schedule.save(daily())
        self.assertEqual((await self.manual(99))["status"], "rejected")
        await self.schedule.tick(self.now)
        self.assertEqual(self.h.data["targetC"], 25)

    async def test_newer_weekly_beats_earlier_one_time_within_minute(self):
        from datetime import UTC

        midnight = local("2026-12-25T00:00")
        p = daily()
        p["entries"].append(
            {
                "at": datetime.fromtimestamp(midnight - 10, UTC).isoformat(),
                "targetC": 23,
            }
        )
        self.schedule.save(p)
        self.clock.return_value = midnight
        await self.schedule.tick(midnight)
        self.assertEqual(self.h.data["targetC"], 19)

    async def missed_midnight(self):
        self.schedule.save(daily())
        await self.schedule.tick(self.now)
        midnight = local("2026-12-25T00:00")
        self.clock.return_value = midnight + 51
        self.h.link_failures = 1
        self.h.link_issue = "discovery_stop_failed"
        self.h.publish(None)
        await self.schedule.tick(midnight + 51)
        original = self.h.store.lookup(self.schedule.event_key(midnight, "setTargetC"))
        self.assertEqual(original["status"], "rejected")
        self.assertEqual(original["reason"], "no fresh connection")
        self.clock.return_value = midnight + 120
        return midnight

    async def test_reconcile_rejected_target_after_discovery_stop_failure(self):
        midnight = await self.missed_midnight()
        self.h.publish(self.h.driver.data)
        await self.schedule.tick(midnight + 120)
        await self.schedule.tick(midnight + 121)
        self.assertEqual(self.h.driver.writes, [("setTargetC", 25), ("setTargetC", 19)])
        key = f"sched_test_recovery_1_{int(midnight * 1000)}"
        self.assertEqual(self.h.store.lookup(key)["status"], "verified")

    async def test_recovery_respects_physical_manual_change(self):
        midnight = await self.missed_midnight()
        self.h.driver.data["targetC"] = 22
        self.h.publish(self.h.driver.data)
        await self.schedule.tick(midnight + 120)
        self.assertEqual(self.h.driver.writes, [("setTargetC", 25)])
        self.assertEqual(self.h.data["targetC"], 22)

    async def test_recovery_does_not_reignite_off_heater(self):
        midnight = await self.missed_midnight()
        self.h.driver.data.update(state="off", autoStartStop=True)
        self.h.publish(self.h.driver.data)
        await self.schedule.tick(midnight + 120)
        self.assertEqual(self.h.driver.writes, [("setTargetC", 25)])
