import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from diesel_heater_controller.connector import Simulator
from diesel_heater_controller.core import Heater, Store
from diesel_heater_controller.health import recover_if_needed


class Watchdog(unittest.IsolatedAsyncioTestCase):
    async def test_retry_recovery_and_isolation(self):
        store = Store(":memory:")
        self.addCleanup(store.db.close)
        driver = Simulator()
        h = Heater("demo", driver, {}, store)
        other = Heater("aft", Simulator(), {}, store)
        other.publish(other.driver.data)
        failure = ConnectionError("private detail")
        failure.health_code = "discovery_stop_failed"
        connect = driver.connect
        attempts = 0

        async def flaky(binding):
            nonlocal attempts
            attempts += 1
            if attempts < 4:
                raise failure
            await connect(binding)

        driver.connect = flaky
        driver.recover_service = AsyncMock(return_value="restart_requested")
        delays = []

        async def retry(delay):
            delays.append(delay)
            self.assertFalse(h.snapshot()["connected"])
            self.assertEqual(h.snapshot()["consecutiveFailures"], len(delays))
            self.assertEqual(h.discovery_failures, len(delays))
            self.assertEqual(h.snapshot()["linkIssue"], failure.health_code)
            self.assertIsNone(other.snapshot()["linkIssue"])
            await recover_if_needed([h], 10000 + len(delays))

        publish = h.publish
        done = asyncio.Event()

        def publish_and_signal(report):
            publish(report)
            if report:
                done.set()

        h.publish = publish_and_signal
        with (
            patch("diesel_heater_controller.core.asyncio.sleep", retry),
            self.assertLogs("diesel_heater_controller.core", level="INFO") as logs,
        ):
            worker = asyncio.create_task(h.run())
            try:
                await asyncio.wait_for(done.wait(), 2)
                self.assertTrue(h.snapshot()["connected"])
                self.assertIsNone(h.snapshot()["linkIssue"])
                self.assertEqual(h.snapshot()["consecutiveFailures"], 0)
                self.assertEqual(h.discovery_failures, 0)
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
        self.assertEqual(delays, [1, 2, 4])
        driver.recover_service.assert_awaited_once()
        self.assertIn("telemetry restored", str(logs.output))
        self.assertNotIn("private detail", str(logs.output))
        self.assertFalse(driver.writes)
