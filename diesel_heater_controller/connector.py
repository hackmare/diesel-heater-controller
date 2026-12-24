"""A connector publishes complete observations, never optimistic command results."""

import asyncio
from collections.abc import AsyncIterator
from typing import Protocol


class Connector(Protocol):
    def capabilities(self) -> dict: ...
    async def discover(self) -> list[dict]: ...
    async def connect(self, binding: dict) -> None: ...
    def observe(self) -> AsyncIterator[dict]: ...
    async def apply(self, operation: str, value: object) -> None: ...
    async def disconnect(self) -> None: ...


class Simulator:
    def __init__(self):
        self.live = False
        self.writes = []
        self.wake = asyncio.Event()
        self.data = {
            "state": "off",
            "mode": None,
            "targetC": 18,
            "gear": None,
            "ambientC": 20,
            "bodyC": 36,
            "supplyV": 25.5,
            "autoStartStop": False,
            "fault": None,
        }

    def capabilities(self):
        return {
            "temperatureControl": True,
            "gearRange": [1, 10],
            "targetRangeC": [0, 40],
            "autoStartStop": True,
            "factoryTimers": None,
            "simulated": True,
            "operations": [
                "setTargetC",
                "setGear",
                "setMode",
                "setAutoStartStop",
                "start",
                "stop",
            ],
        }

    async def discover(self):
        return [{"name": "simulator"}]

    async def connect(self, binding):
        self.live = True
        self.wake.set()

    async def disconnect(self):
        self.live = False
        self.wake.set()

    async def observe(self):
        while self.live:
            self.wake.clear()
            yield dict(self.data)
            try:
                await asyncio.wait_for(self.wake.wait(), 1)
            except TimeoutError:
                pass

    async def apply(self, operation, value):
        if not self.live:
            raise ConnectionError()
        self.writes.append((operation, value))
        s = self.data
        if operation == "start":
            s.update(state="running", mode="thermostat")
        elif operation == "stop":
            s.update(state="off", mode=None, gear=None)
        elif operation == "setTargetC":
            s["targetC"] = value
        elif operation == "setGear":
            s["gear"] = value
        elif operation == "setMode":
            s.update(mode=value, gear=4 if value == "gear" else None)
        elif operation == "setAutoStartStop":
            s["autoStartStop"] = value
        else:
            raise ValueError("Unsupported operation")
        self.wake.set()
