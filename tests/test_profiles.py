import unittest
from unittest.mock import patch

from diesel_heater_controller.connector import Simulator
from diesel_heater_controller.core import Conflict, Heater, Store, instant


def clock(t):
    return instant("2027-01-01T" + t + "Z")


def weekly(t):
    return {"time": t, "days": list(range(7))}


def settings(target):
    return {
        "zone": "UTC",
        "revision": 0,
        "enabled": True,
        "entries": [{**weekly("00:00"), "targetC": target}],
        "windows": [],
        "overrideUntil": None,
    }


class NamedProfiles(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        patcher = patch("time.time", return_value=clock("06:00"))
        self.time = patcher.start()
        self.addCleanup(patcher.stop)
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)
        self.driver = Simulator()
        self.driver.data.update(state="running", mode="thermostat", targetC=20)
        self.restart()

        async def apply(op, value):
            self.driver.writes.append((op, value))
            self.driver.data["targetC"] = value
            self.h.publish(self.driver.data)

        self.driver.apply = apply

    def restart(self):
        self.h = Heater("saloon", self.driver, {}, self.store)
        self.h.publish(self.driver.data)
        self.library = self.h.schedule.profiles

    def edit(self, name, action="create", **kw):
        return self.library.update(
            {"name": name, "action": action, "revision": self.library.revision, **kw}
        )

    async def tick(self, t):
        self.time.return_value = clock(t)
        await self.h.schedule.tick(clock(t))
        return self.h.snapshot()["activeProfile"]

    async def test_switches_are_exclusive_and_do_not_resume(self):
        self.h.schedule.save(settings(20))
        self.edit(
            "Working", profile=settings(23), calendar=[weekly("07:00"), weekly("17:00")]
        )
        self.edit("Away", profile=settings(14), calendar=[weekly("09:00")])
        self.assertEqual(await self.tick("06:59"), "Default")
        self.assertEqual(await self.tick("07:00:01"), "Working")
        self.assertEqual(await self.tick("09:00:01"), "Away")
        self.restart()
        self.assertEqual(await self.tick("16:59"), "Away")
        self.assertEqual(await self.tick("17:00:01"), "Working")
        self.assertEqual(
            self.driver.writes,
            [("setTargetC", 23), ("setTargetC", 14), ("setTargetC", 23)],
        )
        self.assertEqual(
            Heater("aft", Simulator(), {}, self.store).schedule.profiles.active,
            "Default",
        )

    async def test_inactive_edits_manual_and_legacy(self):
        self.h.schedule.save(settings(19))
        self.edit("Weekend", profile=settings(24), calendar=[weekly("09:00")])
        self.edit("Weekend", "save", profile=settings(22), calendar=[weekly("09:00")])
        await self.tick("06:00")
        self.assertEqual(self.driver.writes, [("setTargetC", 19)])
        self.edit("Weekend", "activate")
        await self.tick("06:01")
        self.assertEqual(self.h.schedule.profile["entries"][0]["targetC"], 22)
        self.edit("Default", "activate")
        self.restart()
        self.assertEqual(self.h.schedule.profile["entries"][0]["targetC"], 19)
        self.edit("Weekend", "delete")
        self.assertEqual(len(self.library.read()["items"]), 1)

    async def test_disabled_schedule_can_yield_and_old_stop_is_inactive(self):
        self.edit(
            "Night",
            profile={**settings(18), "enabled": False},
            calendar=[weekly("07:00")],
        )
        self.edit("Working", profile=settings(22), calendar=[weekly("08:00")])
        self.h.schedule.save(
            {**settings(21), "entries": [{**weekly("08:00"), "action": "stop"}]}
        )
        self.assertEqual(await self.tick("07:00"), "Night")
        self.assertEqual(await self.tick("08:00"), "Working")
        self.assertEqual(self.driver.writes, [("setTargetC", 22)])

    async def test_reject_collisions_stale_edits_and_invalid_calendar(self):
        self.edit("Away", profile=settings(12), calendar=[])
        with self.assertRaises(Conflict):
            self.edit("away", profile=settings(15), calendar=[])
        with self.assertRaises(Conflict):
            self.edit("Default", "delete")
        with self.assertRaises(Conflict):
            self.edit("Away", "activate", revision=0)
        with self.assertRaises(ValueError):
            self.edit(
                "Away",
                "save",
                profile=settings(14),
                calendar=[{**weekly("12:00"), "action": "start"}],
            )
        self.assertEqual(self.library.active, "Default")

    async def test_only_future_activations_and_same_time_edit_order(self):
        self.edit("Working", profile=settings(22), calendar=[weekly("07:00")])
        self.edit("Away", profile=settings(12), calendar=[weekly("07:00")])
        self.edit("Working", "save", profile=settings(24), calendar=[weekly("07:00")])
        self.assertEqual(await self.tick("07:00"), "Away")
        self.edit("Weekend", profile=settings(21), calendar=[weekly("06:59")])
        self.assertEqual(await self.tick("07:01"), "Away")
        self.restart()
        self.assertEqual(await self.tick("07:02"), "Away")
        self.assertEqual(self.driver.writes, [("setTargetC", 12)])

    async def test_offline_selection_no_power_replay(self):
        self.edit("Working", profile=settings(22), calendar=[weekly("07:00")])
        p = settings(12)
        p["entries"] = [{**weekly("08:00"), "action": "stop"}]
        self.edit(
            "Away",
            profile=p,
            calendar=[{"at": "2027-01-01T08:00:00Z", "every": 1, "unit": "months"}],
        )
        self.time.return_value = clock("08:00:15")
        self.restart()
        self.assertEqual(await self.tick("08:00:16"), "Away")
        self.assertFalse(self.driver.writes)

    async def test_switch_before_same_instant_new_target(self):
        p = settings(12)
        p["entries"].append({**weekly("07:00"), "targetC": 17})
        self.edit("Working", profile=p, calendar=[weekly("07:00")])
        self.assertEqual(await self.tick("07:00:01"), "Working")
        self.assertEqual(self.driver.writes, [("setTargetC", 17)])
