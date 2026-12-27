import tempfile
import unittest
from unittest.mock import patch

from diesel_heater_controller.connector import Simulator
from diesel_heater_controller.core import Heater, Store


class Maintenance(unittest.TestCase):
    def test_interrupted_warmup_and_cooldown_require_local_check(self):
        for phase in ("warming", "cooling"):
            with self.subTest(phase=phase):
                store = Store(":memory:")
                self.addCleanup(store.db.close)
                h = Heater("one", Simulator(), {}, store)
                h.maintenance.transition(phase)
                recovered = Heater("one", Simulator(), {}, store)
                self.assertEqual(recovered.maintenance.snapshot()["phase"], "check")
                self.assertFalse(recovered.driver.writes)

    def test_observed_intervals_and_recovery(self):
        with tempfile.TemporaryDirectory() as folder:
            path = folder + "/test.sqlite"
            store = Store(path)
            h = Heater("one", Simulator(), {}, store)

            def report(t, state="running", fault=None):
                with patch("time.monotonic", return_value=t):
                    h.publish({"state": state, "fault": fault})

            report(0)
            report(2)
            report(3, "cooling")
            report(4, "off")
            report(5)
            report(40)
            report(41, fault=1)
            report(42)
            h.publish(None)
            report(43)
            report(46)
            self.assertEqual(h.maintenance.snapshot()["runningSeconds"], 5)
            self.assertIsNone(h.maintenance.snapshot()["lastCleanedAt"])
            h.maintenance.transition("running")
            store.db.close()
            store = Store(path)
            self.addCleanup(store.db.close)
            h = Heater("one", Simulator(), {}, store)
            self.assertEqual(h.maintenance.snapshot()["phase"], "check")
            report(47)
            self.assertEqual(h.maintenance.snapshot()["runningSeconds"], 5)
            other = Heater("two", Simulator(), {}, store)
            self.assertEqual(other.maintenance.snapshot()["runningSeconds"], 0)
            self.assertEqual(other.maintenance.snapshot()["phase"], "idle")
            self.assertFalse(h.driver.writes)


class Settings(unittest.IsolatedAsyncioTestCase):
    async def test_reminder(self):
        from diesel_heater_controller.core import Conflict

        with tempfile.TemporaryDirectory() as folder:
            path = folder + "/test.sqlite"
            store = Store(path)
            h = Heater("one", Simulator(), {}, store)
            m = h.maintenance
            self.assertEqual(m.snapshot()["intervalHours"], 100)
            self.assertEqual(m.snapshot()["durationMinutes"], 20)
            request = {
                "action": "configure",
                "revision": 0,
                "durationMinutes": 8,
                "intervalHours": 2,
            }
            for bad in [
                {"durationMinutes": 21},
                {"durationMinutes": 0},
                {"intervalHours": 0},
                {"intervalHours": True},
                {"intervalHours": 2.5},
            ]:
                with self.assertRaises(ValueError):
                    await m.action({**request, **bad})
            store.db.execute("UPDATE maintenance SET seconds=7199 WHERE heater='one'")
            self.assertFalse((await m.action(request))["reminderDue"])
            with self.assertRaises(Conflict):
                await m.action(request)
            for now in (10, 11):
                m.observe({"state": "running"}, now)
            self.assertTrue(m.snapshot()["reminderDue"])
            await m.tick()
            self.assertFalse(h.driver.writes)
            self.assertEqual(m.snapshot()["phase"], "idle")
            store.db.close()
            store = Store(path)
            self.addCleanup(store.db.close)
            m = Heater("one", Simulator(), {}, store).maintenance
            self.assertEqual(m.snapshot()["durationMinutes"], 8)
            self.assertTrue(m.snapshot()["reminderDue"])
            self.assertEqual(
                Heater("two", Simulator(), {}, store).maintenance.snapshot()[
                    "intervalHours"
                ],
                100,
            )
            m.transition("running")
            with self.assertRaises(Conflict):
                await m.action({**request, "revision": 2})
            m.transition("idle", reset=True)
            self.assertFalse(m.snapshot()["reminderDue"])
            self.assertEqual(m.snapshot()["intervalHours"], 2)
