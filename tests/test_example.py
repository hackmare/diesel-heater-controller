import json
import unittest
from pathlib import Path


class SnapshotTest(unittest.TestCase):
    def test_stopped_heater_retains_target(self):
        path = Path(__file__).resolve().parents[1] / "docs/example.json"
        snapshot = json.loads(path.read_text())
        self.assertEqual(snapshot["apiVersion"], 1)
        self.assertEqual(snapshot["state"], "off")
        self.assertIsNone(snapshot["mode"])
        self.assertEqual(snapshot["targetC"], 18)
        self.assertIsNone(snapshot["capabilities"]["factoryTimers"])
