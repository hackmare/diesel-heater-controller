import unittest
from datetime import datetime

from diesel_heater_controller.core import instant
from diesel_heater_controller.schedule import check_profile, due, inside


def profile(**update):
    return dict(
        {
            "revision": 0,
            "zone": "America/Vancouver",
            "enabled": True,
            "overrideUntil": None,
            "windows": [],
            "entries": [{"days": list(range(7)), "time": "04:00", "targetC": 15}],
        },
        **update,
    )


class ScheduleTest(unittest.TestCase):
    def test_window(self):
        p = profile(windows=[{"days": [0], "start": "22:00", "end": "05:00"}])
        check_profile(p)
        self.assertTrue(inside(p, datetime(2025, 1, 7, 4)))
        self.assertFalse(inside(p, datetime(2025, 1, 7, 5)))
        with self.assertRaises(ValueError):
            check_profile(dict(p, windows=p["windows"] * 2))

    def test_early_late_override(self):
        p = profile()
        t = instant("2025-01-01T04:00:00-08:00")
        self.assertIsNone(due(p, t - 1))
        self.assertEqual(due(p, t + 30), (t, 15))
        self.assertIsNone(due(p, t + 60))
        self.assertIsNone(due(profile(overrideUntil="2025-01-02T00:00:00Z"), t))

    def test_fall_repeat(self):
        p = profile(
            zone="America/New_York", entries=[dict(days=[6], time="01:30", targetC=17)]
        )
        self.assertIsNotNone(due(p, instant("2025-11-02T05:30:00Z")))
        self.assertIsNone(due(p, instant("2025-11-02T06:30:00Z")))


class RecoveryTest(unittest.IsolatedAsyncioTestCase):
    async def test_missed_when_service_down(self):
        from diesel_heater_controller.core import Heater, Store
        from diesel_heater_controller.connector import Simulator
        from unittest.mock import patch

        store = Store(":memory:")
        self.addCleanup(store.db.close)
        heater = Heater("test", Simulator(), {}, store)
        t = instant("2025-01-01T04:00:00-08:00")
        with patch("time.time", return_value=t - 300):
            heater.schedule.save(profile())
        for _ in range(2):
            recovered = Heater("test", Simulator(), {}, store)
            await recovered.schedule.tick(t + 120)
        results = [r["data"] for r in store.history("test") if r["type"] == "command"]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["status"], "missed")
        self.assertIsNone(results[0]["attemptedAt"])

    def test_duplicate_radio_binding_rejected_before_connection(self):
        from diesel_heater_controller.__main__ import build
        from diesel_heater_controller.connector import Simulator
        from diesel_heater_controller.core import Store
        from unittest.mock import Mock, patch

        store = Store(":memory:")
        self.addCleanup(store.db.close)
        plugin = Mock()
        plugin.name = "radio"
        plugin.load.return_value = Simulator
        with (
            patch(
                "diesel_heater_controller.__main__.entry_points", return_value=[plugin]
            ),
            patch("diesel_heater_controller.__main__.Store", return_value=store),
        ):
            with self.assertRaisesRegex(ValueError, "Duplicate device"):
                build(
                    dict(
                        database=":memory:",
                        heaters={
                            key: dict(connector="radio", binding={"address": addr})
                            for key, addr in (
                                ("first", "EXAMPLE"),
                                ("second", "example"),
                            )
                        },
                    )
                )
