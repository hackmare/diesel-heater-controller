"""Real loopback service and real clock, exclusively synthetic heaters."""

import json
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path


class ProcessTest(unittest.TestCase):
    def test_profile_survives_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            base = [sys.executable, "-m", "diesel_heater_controller"]
            subprocess.run([*base, "init", path], check=True)
            cfg = json.loads(path.read_text())
            cfg["heaters"]["second"] = {"connector": "simulator"}
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                cfg["port"] = sock.getsockname()[1]
            path.write_text(json.dumps(cfg))

            def call(route, payload=None):
                request = urllib.request.Request(
                    f"http://127.0.0.1:{cfg['port']}/v1/heaters/" + route,
                    method="PUT" if payload else "GET",
                    headers={
                        "Authorization": "Bearer " + cfg["token"],
                        "Content-Type": "application/json",
                    },
                    data=json.dumps(payload).encode() if payload else None,
                )
                with urllib.request.urlopen(request, timeout=2) as reply:
                    return json.load(reply)

            def start():
                p = subprocess.Popen([*base, "serve", path], stdout=subprocess.DEVNULL)
                self.addCleanup(stop, p)
                for _ in range(100):
                    try:
                        if call("demo")["connected"]:
                            return p
                    except OSError:
                        pass
                    time.sleep(0.05)
                self.fail("Controller did not start")

            def stop(p):
                if p.poll() is None:
                    p.terminate()
                p.wait(timeout=4)

            def wait_for(value):
                for _ in range(100):
                    if call("demo")["targetC"] == value:
                        return
                    time.sleep(0.1)
                self.fail("Missing scheduled change")

            server = start()
            profile = call("demo/profile")
            now = datetime.now(timezone.utc)
            profile.update(
                enabled=True,
                entries=[
                    dict(at=(now + timedelta(seconds=delay)).isoformat(), targetC=v)
                    for delay, v in [(1, 15), (5, 20)]
                ],
            )
            call("demo/profile", profile)
            wait_for(15)
            stop(server)
            server = start()
            wait_for(20)
            self.assertEqual(call("second")["targetC"], 18)
            self.assertEqual(call("demo")["health"]["controllerRestarts"], 1)
            self.assertEqual(
                [e["event"] for e in call("demo/health")],
                ["controller_restart", "controller_start"],
            )
            log = [e["data"] for e in call("demo/history") if e["type"] == "command"]
            self.assertEqual(
                [(e["status"], e["value"]) for e in log],
                [("pending", 15), ("verified", 15), ("pending", 20), ("verified", 20)],
            )
            stop(server)
