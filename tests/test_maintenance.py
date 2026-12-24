import tempfile
import unittest
from unittest.mock import patch

from diesel_heater_controller.connector import Simulator
from diesel_heater_controller.core import Heater, Store


class Maintenance(unittest.TestCase):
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
