"""All devices here are independent simulators on loopback."""

import asyncio
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from diesel_heater_controller.__main__ import build
from test_api import cmd


class Fleet(unittest.IsolatedAsyncioTestCase):
    def test_duplicate_id_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.json"
            base = [sys.executable, "-m", "diesel_heater_controller"]
            init = subprocess.run(
                [*base, "init", path, "--heater", "aft", "--heater", "aft"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertIn("Duplicate heater ID", init.stderr)
            self.assertFalse(path.exists())
            path.write_text('{"heaters":{"aft":{},"aft":{}}}')
            path.chmod(0o600)
            serve = subprocess.run(
                [*base, "serve", path], capture_output=True, text=True, timeout=5
            )
            self.assertIn("Duplicate configuration key", serve.stderr)

    async def test_many_simulators(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.json"
            ids = [f"zone_{i}" for i in range(32)]
            args = [arg for name in ids for arg in ("--heater", name)]
            await asyncio.to_thread(
                subprocess.run,
                [sys.executable, "-m", "diesel_heater_controller", "init", path, *args],
                check=True,
                timeout=5,
            )
            config = json.loads(path.read_text())
            auth = {"Authorization": "Bearer " + config["token"]}
            async with TestClient(TestServer(build(config)), headers=auth) as client:

                async def read(suffix=""):
                    response = await client.get("/v1/heaters" + suffix)
                    self.assertEqual(response.status, 200)
                    return await response.json()

                async with asyncio.timeout(10):
                    while not all(d["connected"] for d in await read()):
                        await asyncio.sleep(0.02)
                self.assertEqual([d["heaterId"] for d in await read()], ids)

                async def change(i, name):
                    base = "/v1/heaters/" + name
                    response = await client.post(
                        base + "/commands", json=cmd(key="test_" + name, v=i + 1)
                    )
                    self.assertEqual((await response.json())["status"], "verified")
                    profile = await read("/" + name + "/profile")
                    profile["entries"] = [dict(time="06:00", days=[0], targetC=i + 1)]
                    self.assertEqual(
                        (await client.put(base + "/profile", json=profile)).status, 200
                    )

                await asyncio.gather(*(change(i, k) for i, k in enumerate(ids)))
            async with TestClient(TestServer(build(config)), headers=auth) as client:
                for i, name in enumerate(ids):
                    profile = await read("/" + name + "/profile")
                    self.assertEqual(profile["entries"][0]["targetC"], i + 1)
                    results = [
                        e["data"]
                        for e in await read("/" + name + "/history")
                        if e["type"] == "command"
                    ]
                    self.assertEqual(
                        [(r["heaterId"], r["value"]) for r in results],
                        [(name, i + 1)] * 2,
                    )
