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
