"""Attended high power, with verified temporary mode change and restoration."""

import asyncio
import json
import logging
import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from .core import Conflict, encode, instant, utc, validate

WARMUP_SECONDS = 300
STARTUP_TIMEOUT = 300
COOLDOWN_TIMEOUT = 600


class Maintenance:
    def __init__(self, heater):
        self.h = heater
        self.db = heater.store.db
        self.last = None
        self.deadline = None
        self.cycle = json.loads(
            self.db.execute(
                "SELECT cycle FROM maintenance WHERE heater=?", (heater.id,)
            ).fetchone()[0]
            or '{"phase":"idle"}'
        )
        self.settings = self.cycle.pop(
            "settings", {"durationMinutes": 20, "intervalHours": 100}
        )
        if self.cycle["phase"] in (
            "starting",
            "warming",
            "running",
            "restoring",
            "cooling",
        ):
            # Never replay a power command after process restart.
            self.transition("check")

    def observe(self, report, now):
        running = (
            report and report.get("state") == "running" and report.get("fault") is None
        )
        if running and self.last is not None and 0 < now - self.last < 7:
            self.db.execute(
                "UPDATE maintenance SET seconds=seconds+? WHERE heater=?",
                (now - self.last, self.h.id),
            )
        self.last = now if running else None
        phase = self.cycle["phase"]
        if phase == "running" and (
            not running or report.get("mode") != "gear" or report.get("gear") != 10
        ):
            self.transition("check")
        elif phase == "warming" and (
            not report
            or report.get("fault") is not None
            or report.get("state") not in ("starting", "running")
            or (
                self.cycle.get("warmupStartedAt")
                and (
                    not running
                    or report.get("mode") != self.cycle["previousMode"]
                    or (
                        self.cycle["previousMode"] == "gear"
                        and report.get("gear") != self.cycle["previousGear"]
                    )
                )
            )
        ):
            self.cycle["issue"] = "Warm-up interrupted before HH10"
            self.transition("check")
        elif phase == "cooling" and (
            not report
            or report.get("fault") is not None
            or report.get("state") not in ("cooling", "off")
        ):
            self.transition("check")

    def snapshot(self):
        seconds, tracked, cleaned, rev = self.db.execute(
            "SELECT seconds,tracked,cleaned,revision FROM maintenance WHERE heater=?",
            (self.h.id,),
        ).fetchone()
        return {
            "thermostatStart": True,
            "offStart": True,
            "warmupSeconds": WARMUP_SECONDS,
            "runningSeconds": int(seconds),
            "trackingSince": tracked,
            "lastCleanedAt": cleaned,
            "revision": rev,
            **self.cycle,
            **self.settings,
            "reminderDue": seconds >= self.settings["intervalHours"] * 3600,
            "remainingSeconds": max(0, round(self.deadline - time.monotonic()))
            if self.deadline is not None
            else None,
        }

    def transition(self, phase, *, reset=False, settings=None):
        settings = self.settings if settings is None else settings
        next_cycle = (
            {"phase": phase} if phase == "idle" else {**self.cycle, "phase": phase}
        )
        if phase not in ("warming", "running", "cooling"):
            self.deadline = None
        cleaned = utc() if reset else None
        self.db.execute(
            """UPDATE maintenance SET cycle=?, revision=revision+1,
            seconds=CASE WHEN ? IS NULL THEN seconds ELSE 0 END,
            cleaned=COALESCE(?,cleaned) WHERE heater=?""",
            (
                encode(dict(next_cycle, settings=settings)),
                cleaned,
                cleaned,
                self.h.id,
            ),
        )
        self.settings = settings
        self.cycle = next_cycle
        if reset:
            self.last = None
        self.h.store.emit(self.h.id, "maintenance", self.snapshot())

    async def command(self, operation, value):
        result = await self.h._command_locked(
            {
                "requestId": str(uuid4()),
                "operation": operation,
                "value": value,
                "expiresAt": (datetime.now(UTC) + timedelta(seconds=10)).isoformat(),
            },
            maintenance=True,
        )
        return result["status"] == "verified"

    def configure(self, request):
        if set(request) != {"action", "revision", "durationMinutes", "intervalHours"}:
            raise ValueError("Invalid settings fields")
        duration, interval = request["durationMinutes"], request["intervalHours"]
        if (
            type(duration) is not int
            or not 1 <= duration <= 20
            or type(interval) is not int
            or not 1 <= interval <= 2147483647
            or type(request["revision"]) is not int
        ):
            raise ValueError("Invalid maintenance settings")
        if (
            self.h.lock.locked()
            or self.cycle["phase"] != "idle"
            or request["revision"] != self.snapshot()["revision"]
        ):
            raise Conflict("Cycle changed")
        self.transition(
            "idle", settings={"durationMinutes": duration, "intervalHours": interval}
        )
        return self.snapshot()

    async def action(self, request):
        if isinstance(request, dict) and request.get("action") == "configure":
            return self.configure(request)
        if (
            not isinstance(request, dict)
            or request.get("onSite") is not True
            or type(request.get("revision")) is not int
            or request.get("action") not in ("begin", "end", "complete", "dismiss")
        ):
            raise ValueError("Invalid manual cycle")
        action = request["action"]
        keys = {"revision", "action", "onSite"}
        if action == "begin":
            keys.update(("minutes", "previousGear", "observedAt"))
            if request.get("previousState") == "off":
                keys.add("previousState")
            elif request.get("previousMode") == "thermostat":
                keys.update(
                    ("previousMode", "previousTargetC", "previousAutoStartStop")
                )
        if set(request) != keys:
            raise ValueError("Invalid fields")
        if self.h.lock.locked():
            raise Conflict("Busy")
        async with self.h.lock:
            s = self.h.snapshot()
            m = s["maintenance"]
            if m["revision"] != request["revision"]:
                raise Conflict("Cycle changed")
            if action == "begin":
                started = time.time()
                minutes = request["minutes"]
                gear = request["previousGear"]
                thermostat = request.get("previousMode") == "thermostat"
                if (
                    m["phase"] != "idle"
                    or not 0 <= time.time() - instant(request["observedAt"]) < 12
                    or type(minutes) is not int
                    or not 1 <= minutes <= 20
                ):
                    raise ValueError("Need fresh observations and an idle cycle")
                if request.get("previousState") == "off":
                    await self.start_off(s, gear, minutes, started)
                else:
                    if thermostat:
                        if (
                            gear is not None
                            or s.get("mode") != "thermostat"
                            or request["previousTargetC"] != s.get("targetC")
                            or request["previousAutoStartStop"]
                            != s.get("autoStartStop")
                        ):
                            raise ValueError(
                                "Need a running thermostat with restorable settings"
                            )
                    elif gear != s.get("gear") or type(gear) is not int:
                        raise ValueError("Need a running heater in a lower gear")
                    self.cycle = self.running_context(s, started)
                    self.cycle.update(
                        minutes=minutes,
                        startedAt=datetime.fromtimestamp(started, UTC).isoformat(),
                    )
                    await self.enter_high()
            elif action == "end" and m["phase"] == "running":
                await self.restore(False)
            elif action == "end" and m["phase"] == "warming":
                await self.finish_off(False)
            elif (action == "complete" and m["phase"] == "finished") or (
                action == "dismiss" and m["phase"] in ("finished", "check")
            ):
                if not s["connected"] or not (
                    s["state"] in ("off", "cooling")
                    or s.get("mode") == "thermostat"
                    or (s.get("mode") == "gear" and s.get("gear") in range(1, 10))
                ):
                    raise Conflict("Confirm heater left HH10")
                self.transition("idle", reset=action == "complete")
            else:
                raise Conflict("Invalid cycle transition")
            return self.snapshot()

    def running_context(self, s, started):
        caps = s["capabilities"]
        if s.get("mode") == "thermostat":
            target, auto = s.get("targetC"), s.get("autoStartStop")
            if (
                s.get("gear") is not None
                or validate(s, "setMode", "gear")
                or validate(s, "setTargetC", target)
                or "setGear" not in caps["operations"]
                or not caps.get("gearRange")
                or caps["gearRange"][1] != 10
                or (caps.get("autoStartStop") and type(auto) is not bool)
                or (auto is not None and validate(s, "setAutoStartStop", auto))
            ):
                raise ValueError("Need a running thermostat with restorable settings")
            return {
                "previousMode": "thermostat",
                "previousTargetC": target,
                "previousAutoStartStop": auto,
                "previousGear": None,
                **self.h.schedule.cleaning_context(started),
            }
        gear = s.get("gear")
        if (
            type(gear) is not int
            or not 1 <= gear < 10
            or validate(s, "setGear", 10)
            or validate(s, "setGear", gear)
        ):
            raise ValueError("Need a running heater in a lower gear")
        return {"previousMode": "gear", "previousGear": gear}

    async def start_off(self, s, gear, minutes, started):
        caps = s["capabilities"]
        if (
            s["state"] != "off"
            or gear is not None
            or validate(s, "start", True)
            or validate(s, "stop", True)
            or not {"setGear", "setMode", "setTargetC"} <= set(caps["operations"])
            or not caps.get("gearRange")
            or caps["gearRange"][1] != 10
            or (
                caps.get("autoStartStop")
                and "setAutoStartStop" not in caps["operations"]
            )
        ):
            raise ValueError(
                "Need a stopped heater with start, stop and restorable HH10 control"
            )
        self.cycle = {
            "returnOff": True,
            "minutes": minutes,
            "startedAt": datetime.fromtimestamp(started, UTC).isoformat(),
            **self.h.schedule.cleaning_context(started),
        }
        self.transition("starting")
        epoch = self.h.epoch
        try:
            if not await self.command("start", True) or epoch != self.h.epoch:
                raise Conflict("Check physical heater")
            self.deadline = time.monotonic() + STARTUP_TIMEOUT
            self.transition("warming")
        finally:
            if self.cycle["phase"] == "starting":
                self.transition("check")

    async def enter_high(self):
        self.transition("starting")
        epoch = self.h.epoch
        try:
            if self.cycle["previousMode"] == "thermostat" and not await self.command(
                "setMode", "gear"
            ):
                raise Conflict("Check physical heater")
            if epoch != self.h.epoch or not await self.command("setGear", 10):
                raise Conflict("Check physical heater")
            if epoch != self.h.epoch:
                raise Conflict("Check physical heater")
            self.deadline = time.monotonic() + 60 * self.cycle["minutes"]
            self.transition("running")
        finally:
            if self.cycle["phase"] == "starting":
                self.transition("check")

    async def warm(self, s, now):
        if not self.cycle.get("warmupStartedAt"):
            if s["state"] == "running":
                try:
                    context = self.running_context(s, instant(self.cycle["startedAt"]))
                except ValueError:
                    self.cycle["issue"] = (
                        "Default operating settings cannot be restored"
                    )
                    await self.finish_off(False, failed=True)
                    return
                for key in (
                    "previousScheduleEnabled",
                    "previousProfile",
                    "previousScheduleEntry",
                ):
                    context[key] = self.cycle[key]
                self.cycle.update(context, warmupStartedAt=utc())
                self.deadline = now + WARMUP_SECONDS
                self.transition("warming")
            elif now >= self.deadline:
                self.cycle["issue"] = (
                    "Heater did not reach running state during startup"
                )
                await self.finish_off(False, failed=True)
        elif now >= self.deadline:
            # Verify the same running mode before raising the output after warm-up.
            if s["state"] != "running" or s.get("mode") != self.cycle["previousMode"]:
                self.transition("check")
                return
            await self.enter_high()

    async def finish_off(self, elapsed, *, failed=False):
        if self.cycle["phase"] != "restoring":
            self.transition("restoring")
        finish_phase = "check" if failed else "finished" if elapsed else "idle"
        epoch = self.h.epoch
        try:
            if not await self.command("stop", True) or epoch != self.h.epoch:
                raise Conflict("Check physical heater")
            if self.h.snapshot()["state"] == "off":
                self.transition(finish_phase)
            else:
                self.cycle["finishPhase"] = finish_phase
                self.deadline = time.monotonic() + COOLDOWN_TIMEOUT
                self.transition("cooling")
        finally:
            if self.cycle["phase"] == "restoring":
                self.transition("check")

    async def restore(self, elapsed):
        s = self.h.snapshot()
        thermostat = self.cycle.get("previousMode") == "thermostat"
        operation = "setMode" if thermostat else "setGear"
        value = "thermostat" if thermostat else self.cycle["previousGear"]
        if s.get("gear") != 10 or validate(s, operation, value):
            self.transition("check")
            raise Conflict("Check physical heater")
        self.transition("restoring")
        epoch = self.h.epoch
        try:
            if not await self.command(operation, value):
                raise Conflict("Check physical heater")
            if thermostat:
                target = self.h.schedule.target_after_cleaning(self.cycle, time.time())
                for op, field, expected in [
                    ("setTargetC", "targetC", target),
                    (
                        "setAutoStartStop",
                        "autoStartStop",
                        self.cycle["previousAutoStartStop"],
                    ),
                ]:
                    current = self.h.snapshot()
                    if expected is None or current.get(field) == expected:
                        continue
                    if (
                        epoch != self.h.epoch
                        or current["state"] != "running"
                        or current.get("mode") != "thermostat"
                        or not await self.command(op, expected)
                    ):
                        raise Conflict("Check physical heater")
                current = self.h.snapshot()
                if (
                    epoch != self.h.epoch
                    or not current["connected"]
                    or current.get("fault") is not None
                    or current.get("gear") == 10
                    or (
                        current.get("mode") != "thermostat"
                        and not (
                            current.get("mode") is None
                            and current["state"] in ("off", "cooling")
                        )
                    )
                    or current.get("targetC") != target
                    or (
                        self.cycle["previousAutoStartStop"] is not None
                        and current.get("autoStartStop")
                        != self.cycle["previousAutoStartStop"]
                    )
                ):
                    raise Conflict("Check physical heater")
                self.cycle["restoredTargetC"] = target
                self.cycle["restoredScheduleEnabled"] = self.h.schedule.profile[
                    "enabled"
                ]
            if self.cycle.get("returnOff"):
                await self.finish_off(elapsed)
            else:
                self.transition("finished" if elapsed else "idle")
        finally:
            if self.cycle["phase"] == "restoring":
                self.transition("check")

    async def tick(self):
        if self.deadline is None:
            return
        async with self.h.lock:
            if self.deadline is None:
                return
            s = self.h.snapshot()
            now = time.monotonic()
            if not s["connected"]:
                self.transition("check")
            elif self.cycle["phase"] == "warming":
                await self.warm(s, now)
            elif self.cycle["phase"] == "cooling":
                if s["state"] == "off":
                    self.transition(self.cycle["finishPhase"])
                elif now >= self.deadline:
                    self.transition("check")
            elif now >= self.deadline:
                await self.restore(True)

    async def run(self):
        while True:
            await asyncio.sleep(0.25)
            try:
                await self.tick()
            except Exception as exc:  # noqa: BLE001 - isolate this heater worker
                logging.getLogger(__name__).error(
                    "Check heater %s locally: %s", self.h.id, type(exc).__name__
                )
