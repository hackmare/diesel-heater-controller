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


class Recovery(unittest.IsolatedAsyncioTestCase):
    async def test_repeated_stalls_budget_and_connected_guard(self):
        from diesel_heater_controller.health import recover_if_needed

        store = Store(":memory:")
        self.addCleanup(store.db.close)
        a = Heater("a", Simulator(), {}, store)
        b = Heater("b", Simulator(), {}, store)
        a.driver.recover_service = AsyncMock(return_value="restart_requested")
        a.discovery_failures = 2
        await recover_if_needed([a, b], 10000)
        a.driver.recover_service.assert_not_awaited()
        a.discovery_failures = 3
        b.publish(b.driver.data)
        await recover_if_needed([a, b], 10000)
        a.driver.recover_service.assert_not_awaited()
        b.publish(None)
        for stamp in (10000, 10001, 10300, 10600, 10900):
            a.discovery_failures = 3
            await recover_if_needed([a, b], stamp)
        self.assertEqual(a.driver.recover_service.await_count, 3)
        self.assertEqual(b.health.data["event"], "bluetooth_recovery_restart_requested")
        self.assertFalse(a.driver.writes)
        self.assertFalse(b.driver.writes)
