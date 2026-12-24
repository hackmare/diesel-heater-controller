import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from diesel_heater_controller.connector import Simulator
from diesel_heater_controller.core import Heater, Store, instant
from diesel_heater_controller.recurrence import repeat_times
from diesel_heater_controller.schedule import changes, check_profile

DAYS = list(range(7))


def profile(*entries):
    return {
        "enabled": True,
        "revision": 0,
        "zone": "UTC",
        "entries": list(entries),
        "windows": [],
        "overrideUntil": None,
    }


def date(clock):
    return "2026-12-24T" + clock + ":00Z"


def timed(start, end, target):
    return {"at": date(start), "until": date(end), "targetC": target}


def weekly(start, end, target):
    return {"time": start, "end": end, "days": DAYS, "targetC": target}


class Scheduling(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = Store(":memory:")
        self.addCleanup(self.db.db.close)
        self.driver = Simulator()
        self.driver.data.update(state="running", mode="thermostat", targetC=21)
        clock = patch("time.time", return_value=instant(date("06:50")))
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.restart()

        async def apply(op, value):
            self.driver.writes.append((op, value))
            if op == "setTargetC":
                self.driver.data.update(targetC=value)
            else:
                self.driver.data.update(state="off" if op == "stop" else "running")
            self.h.publish(self.driver.data)

        self.driver.apply = apply

    def restart(self):
        self.h = Heater("demo", self.driver, {}, self.db)
        self.h.publish(self.driver.data)

    async def tick(self, clock):
        self.clock.return_value = instant(date(clock))
        await self.h.schedule.tick(self.clock.return_value)
        return self.h.data["targetC"]

    async def test_restore_after_nested_overrides_and_restart(self):
        self.h.schedule.save(
            profile(
                weekly("07:00", "11:00", 25),
                timed("08:00", "11:00", 10),
                timed("09:00", "10:00", 16),
            )
        )
        for clock, expected in [
            ("07:00", 25),
            ("08:00", 10),
            ("09:00", 16),
            ("10:00", 10),
        ]:
            self.assertEqual(await self.tick(clock), expected)
        self.restart()
        self.assertEqual(await self.tick("11:00"), 21)

    async def test_manual_holds_until_next_boundary(self):
        p = self.h.schedule.save(
            profile(weekly("07:00", "11:00", 25), timed("09:00", "12:00", 10))
        )
        self.assertEqual(await self.tick("07:00"), 25)
        await self.tick("08:00")
        self.driver.data.update(targetC=20)
        self.h.publish(self.driver.data)
        p["entries"].append({"at": date("23:00"), "action": "stop"})
        self.h.schedule.save(p)
        self.assertEqual(await self.tick("08:00"), 20)
        self.assertEqual(await self.tick("09:00"), 10)
        self.assertEqual(await self.tick("11:00"), 10)
        self.assertEqual(await self.tick("12:00"), 21)

    async def test_creation_order_beats_later_start_and_survives_reordering(self):
        p = self.h.schedule.save(
            profile(timed("08:00", "10:00", 10), weekly("07:00", "11:00", 25))
        )
        self.assertEqual(await self.tick("07:00"), 25)
        p["entries"].reverse()
        p = self.h.schedule.save(p)
        self.restart()
        self.assertEqual(await self.tick("08:00"), 25)
        p["entries"][0]["targetC"] = 11
        self.h.schedule.save(p)
        self.assertEqual(await self.tick("08:00"), 11)
        self.assertEqual(await self.tick("10:00"), 25)

    async def test_weekly_base_resumes_at_expiry(self):
        p = profile(
            {"days": DAYS, "time": "07:00", "targetC": 25},
            {"days": DAYS, "time": "11:00", "targetC": 19},
            timed("09:00", "12:00", 10),
        )
        self.h.schedule.save(p)
        for clock, v in [("07:00", 25), ("09:00", 10), ("11:00", 10), ("12:00", 19)]:
            self.assertEqual(await self.tick(clock), v)

    async def test_power_stop_wins_no_replay_or_target(self):
        self.h.schedule.save(
            profile(
                {"days": DAYS, "time": "07:00", "action": "start"},
                {"at": date("07:00"), "action": "stop"},
                {"at": date("07:00"), "targetC": 23},
                {
                    "at": date("08:00"),
                    "action": "start",
                    "every": 2,
                    "unit": "hours",
                    "through": date("10:00"),
                },
                {"at": date("09:00"), "action": "stop"},
            )
        )
        await self.tick("07:00")
        self.restart()
        for t in ["07:00", "08:00", "09:00", "10:00", "12:00"]:
            await self.tick(t)
        self.assertEqual(
            self.driver.writes,
            [(op, True) for op in ["stop", "start", "stop", "start"]],
        )

    async def test_disconnect_does_not_queue_ignition(self):
        self.driver.data.update(state="off")
        self.h.publish(self.driver.data)
        self.h.schedule.save(profile({"at": date("07:00"), "action": "start"}))
        self.h.publish(None)
        await self.tick("07:00")
        self.h.publish(self.driver.data)
        await self.tick("07:00")
        self.assertFalse(self.driver.writes)
        key = self.h.schedule.event_key(instant(date("07:00")), "start")
        self.assertEqual(self.db.lookup(key)["status"], "rejected")

    async def test_past_start_and_disabled_never_fire(self):
        self.driver.data.update(state="off")
        self.h.publish(self.driver.data)
        self.h.schedule.save(
            profile(
                {"at": date("06:00"), "action": "start"},
                {"at": date("07:00"), "action": "start"},
            )
        )
        await self.tick("06:50")
        self.h.schedule.save({**self.h.schedule.profile, "enabled": False})
        await self.tick("07:00")
        self.assertFalse(self.driver.writes)


class Calendar(unittest.TestCase):
    def test_month_end_and_inclusive_limit(self):
        row = {
            "at": "2027-01-31T09:00Z",
            "action": "start",
            "every": 1,
            "unit": "months",
            "through": "2027-03-31T09:00Z",
        }
        check_profile(profile(row))
        self.assertEqual(
            list(
                repeat_times(
                    row,
                    instant("2027-01-01T00:00Z"),
                    instant("2027-07-01T00:00Z"),
                    ZoneInfo("UTC"),
                )
            ),
            [instant(row["at"]), instant(row["through"])],
        )
        for bad in [0, -1, True, 1.2]:
            with self.assertRaises(ValueError):
                check_profile(profile({**row, "every": bad}))

    def test_overnight_and_dst(self):
        p = profile(weekly("23:00", "02:00", 19))
        self.assertEqual(
            list(changes(p, instant(date("23:30")), instant("2026-12-25T03:00Z"))),
            [(instant("2026-12-25T02:00Z"), "setTargetC", None)],
        )
        row = {"at": "2025-03-02T12:00Z", "action": "stop", "every": 1, "unit": "weeks"}
        times = list(
            repeat_times(
                row,
                instant(row["at"]),
                instant("2025-03-09T12:00Z"),
                ZoneInfo("America/New_York"),
            )
        )
        self.assertEqual(times[-1], instant("2025-03-09T11:00Z"))
