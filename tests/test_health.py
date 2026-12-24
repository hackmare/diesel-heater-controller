import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from diesel_heater_controller.connector import Simulator
from diesel_heater_controller.core import Heater, Store
from diesel_heater_controller.health import reason, watch_service


class Reporting(unittest.IsolatedAsyncioTestCase):
    def test_restart_history_and_recovery(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "history.sqlite"
            store = Store(path)
            h = Heater("aft", Simulator(), {}, store)
            h.health.startup()
            h.health.service("active", "first-private-id")
            h.health.problem("discovery_start_timeout")
            h.health.service("down", None)
            h.health.service("down", None)
            h.health.service("active", "second-private-id")
            h.health.service("active", "second-private-id")
            h.link_failures = 3
            h.publish(h.driver.data)
            store.db.close()
            store = Store(path)
            self.addCleanup(store.db.close)
            h = Heater("aft", Simulator(), {}, store)
            h.health.startup()
            h.health.service("active", "second-private-id")
            data = h.snapshot()["health"]
            self.assertEqual(data["controllerRestarts"], 1)
            self.assertEqual(data["bluetoothRestarts"], 1)
            self.assertEqual(data["reconnections"], 1)
            history = store.history("aft")
            self.assertNotIn("private-id", json.dumps(history))
            self.assertNotIn("private-id", json.dumps(h.snapshot()))
            self.assertEqual(
                [e["data"]["event"] for e in history if e["type"] == "health"],
                [
                    "controller_start",
                    "bluetooth_active",
                    "discovery_start_timeout",
                    "bluetooth_down",
                    "bluetooth_restart",
                    "link_recovered",
                    "controller_restart",
                ],
            )
            self.assertFalse(h.driver.writes)

    async def test_shared_probe_fans_out_and_emits(self):
        store = Store(":memory:")
        self.addCleanup(store.db.close)
        q = asyncio.Queue()
        store.listeners.add(q)
        heaters = [Heater(name, Simulator(), {}, store) for name in ("a", "b")]
        probe = AsyncMock(return_value=("unsupported", None))
        await watch_service(probe, heaters)
        probe.assert_awaited_once()
        self.assertEqual([q.get_nowait()["heaterId"] for _ in heaters], ["a", "b"])
        self.assertTrue(q.empty())

    def test_untrusted_exception_details(self):
        exc = ValueError("private")
        exc.health_code = "private"
        self.assertEqual(reason(exc, "command"), "command_failed")
        exc.health_code = "write_failed"
        self.assertEqual(reason(exc, "command"), "write_failed")
