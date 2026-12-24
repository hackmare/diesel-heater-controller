import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from diesel_heater_controller.core import Store


class RetentionTest(unittest.TestCase):
    def test_snapshot_cutoff_across_heaters_and_restart(self):
        day = 86400
        now = 100 * day
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "controller.sqlite"
            store = Store(path)
            for heater in ("first", "second"):
                with patch("time.time", return_value=now - 30 * day - 1):
                    store.emit(heater, "snapshot", "expired")
                    store.emit(heater, "command", "command")
                    store.emit(heater, "profile", "profile")
                with patch("time.time", return_value=now - 30 * day):
                    store.emit(heater, "snapshot", "boundary")
                with patch("time.time", return_value=now - 8 * day):
                    store.emit(heater, "snapshot", "eight days")
            store.db.close()

            store = Store(path)
            try:
                with patch("time.time", return_value=now):
                    store.emit("third", "snapshot", "trigger")
                for heater in ("first", "second"):
                    self.assertEqual(
                        [event["data"] for event in store.history(heater)],
                        ["command", "profile", "boundary", "eight days"],
                    )
                with patch("time.time", return_value=now + 3600):
                    store.emit("third", "snapshot", "next cleanup")
                self.assertEqual(
                    [event["data"] for event in store.history("first")],
                    ["command", "profile", "eight days"],
                )
            finally:
                store.db.close()
