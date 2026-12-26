import asyncio
import json
import logging
import re
import sqlite3
import time
from datetime import UTC, datetime

from .connector import Connector

SNAPSHOT_RETENTION_SECONDS = 30 * 86400


def utc():
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def encode(obj):
    return json.dumps(obj, sort_keys=True, allow_nan=False, separators=(",", ":"))


def instant(value):
    if not isinstance(value, str):
        raise TypeError("Expected timestamp")
    dt = datetime.fromisoformat(value)
    if not dt.tzinfo:
        raise ValueError("Include a time zone")
    return dt.timestamp()


class Conflict(ValueError):
    pass


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT, heater TEXT, kind TEXT, at REAL, body TEXT);
        CREATE INDEX IF NOT EXISTS health_timeline ON events(heater,seq) WHERE kind='health';
        CREATE INDEX IF NOT EXISTS timeline ON events(heater,seq);
        CREATE TABLE IF NOT EXISTS maintenance(
            heater TEXT PRIMARY KEY, seconds REAL NOT NULL DEFAULT 0,
            tracked TEXT NOT NULL, cleaned TEXT, cycle TEXT, revision INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS commands(id TEXT PRIMARY KEY, input TEXT, result TEXT);
        CREATE INDEX IF NOT EXISTS snapshot_expiry ON events(at) WHERE kind='snapshot';
        """)
        self.next_cleanup = 0
        self.listeners = set()
        for key, result in self.db.execute(
            "SELECT id,result FROM commands WHERE json_extract(result,'$.status')='pending'"
        ).fetchall():
            r = json.loads(result)
            self.complete(r, "unknown", "service restarted before confirmation")

    def emit(self, heater, kind, body, *, live=None):
        now = time.time()
        if now >= self.next_cleanup:
            self.db.execute(
                "DELETE FROM events WHERE kind='snapshot' AND at<?",
                (now - SNAPSHOT_RETENTION_SECONDS,),
            )
            self.db.execute(
                "DELETE FROM events WHERE kind='health' AND at<?",
                (now - SNAPSHOT_RETENTION_SECONDS,),
            )
            self.next_cleanup = now + 3600
        seq = self.db.execute(
            "INSERT INTO events(heater,kind,at,body) VALUES (?,?,?,?)",
            (heater, kind, now, encode(body)),
        ).lastrowid
        event = {
            "sequence": seq,
            "heaterId": heater,
            "type": kind,
            "data": body if live is None else live,
        }
        for q in tuple(self.listeners):
            if q.full():
                self.listeners.discard(q)
                while not q.empty():
                    q.get_nowait()
                q.put_nowait(None)
            else:
                q.put_nowait(event)

    def history(self, heater, limit=100):
        rows = self.db.execute(
            "SELECT seq,kind,body FROM events WHERE heater=? ORDER BY seq DESC LIMIT ?",
            (heater, limit),
        )
        return [{"sequence": i, "type": k, "data": json.loads(b)} for i, k, b in rows][
            ::-1
        ]

    def lookup(self, key, payload=None):
        row = self.db.execute(
            "SELECT input,result FROM commands WHERE id=?", (key,)
        ).fetchone()
        if not row:
            return None
        if payload is not None and payload != row[0]:
            raise Conflict("Request ID reused")
        return json.loads(row[1])

    def complete(self, result, status, reason):
        final = dict(result, status=status, reason=reason, finishedAt=utc())
        self.db.execute(
            "UPDATE commands SET result=? WHERE id=?",
            (encode(final), result["requestId"]),
        )
        self.emit(result["heaterId"], "command", final)
        return final


FIELDS = {
    "setTargetC": "targetC",
    "setGear": "gear",
    "setMode": "mode",
    "setAutoStartStop": "autoStartStop",
}


def matches(s, op, v):
    if op == "start":
        return s["state"] in ("running", "starting")
    if op == "stop":
        return s["state"] in ("off", "cooling")
    return s.get(FIELDS[op]) == v


def validate(s, op, v):
    caps = s["capabilities"]
    if not s["connected"]:
        return "no fresh connection"
    if op not in caps["operations"]:
        return "unsupported or disabled operation"
    if s["state"] in ("fault", "unknown") or s.get("fault") is not None:
        return "fault or unknown state"
    if op in ("start", "stop", "setAutoStartStop") and type(v) is not bool:
        return "expected boolean"
    if op in ("start", "stop") and v is not True:
        return "expected true"
    if op == "start" and s["state"] not in ("off", "running", "starting"):
        return "not ready"
    if op == "setMode" and (v not in ("thermostat", "gear") or s["state"] != "running"):
        return "invalid mode or state"
    if op == "setAutoStartStop" and (
        type(s.get("autoStartStop")) is not bool or s["mode"] != "thermostat"
    ):
        return "unknown flag or outside thermostat mode"
    if op == "setGear" and (s["mode"] != "gear" or s["state"] != "running"):
        return "outside running gear mode"
    if op == "setTargetC" and (
        s["mode"] not in (None, "thermostat") or s.get("targetC") is None
    ):
        return "no thermostat target"
    if op in ("setTargetC", "setGear"):
        bounds = caps.get("targetRangeC" if op == "setTargetC" else "gearRange")
        if not bounds or type(v) is not int or not bounds[0] <= v <= bounds[1]:
            return "outside supported range"


def validate_heater_id(name):
    if not isinstance(name, str) or not re.fullmatch("[a-z][a-z0-9_]{0,47}", name):
        raise ValueError("Invalid heater ID")
    return name


class Heater:
    def __init__(self, name, connector: Connector, binding, store):
        validate_heater_id(name)
        self.id, self.driver, self.binding, self.store = name, connector, binding, store
        from .health import Health
        from .maintenance import Maintenance
        from .schedule import Schedule

        self.store.db.execute(
            "INSERT OR IGNORE INTO maintenance(heater,tracked) VALUES (?,?)",
            (name, utc()),
        )
        self.health = Health(store, name)
        self.schedule = Schedule(self)
        self.lock = asyncio.Lock()
        self.changed = asyncio.Event()
        self.epoch = 0
        self.last = None
        self.link_since = None
        self.link_issue = None
        self.link_failures = 0
        self.discovery_failures = 0

        self.maintenance = Maintenance(self)
        self.revision = 0
        self.data = {
            "state": "unknown",
            "mode": None,
            "fault": None,
            "observedAt": None,
        }

    def snapshot(self):
        return dict(
            self.data,
            heaterId=self.id,
            health=self.health.data,
            linkIssue=self.link_issue,
            consecutiveFailures=self.link_failures,
            maintenance=self.maintenance.snapshot(),
            weeklyTarget=self.schedule.weekly_snapshot(),
            activeProfile=self.schedule.profiles.active,
            profilesRevision=self.schedule.profiles.revision,
            apiVersion=1,
            capabilities=self.driver.capabilities(),
            connected=self.last is not None and time.monotonic() - self.last < 7,
        )

    def publish(self, report):
        now = time.monotonic()
        self.maintenance.observe(report, now)
        if report is None:
            self.epoch += 1
            self.last = None
        else:
            if self.link_failures:
                logging.getLogger(__name__).info(
                    "%s telemetry restored after %d failed attempts (last issue %s)",
                    self.id,
                    self.link_failures,
                    self.link_issue,
                )
                self.health.recovered()
                previous = self.data.get("targetC")
                reported = report.get("targetC")
                if previous is not None and reported is not None:
                    if previous == reported:
                        self.schedule.note_recovery()
                    else:
                        self.schedule.note_manual()
                self.link_issue = None
                self.link_failures = 0
                self.discovery_failures = 0
            if self.last is None or now - self.last >= 7:
                self.link_since = time.time()
            # A changed setpoint on a continuous live link can come from the
            # physical panel. Exclude our own in-flight command readbacks.
            if (
                not self.lock.locked()
                and self.last is not None
                and now - self.last < 7
                and self.data.get("mode") == report.get("mode") == "thermostat"
                and self.data.get("targetC") is not None
                and report.get("targetC") is not None
                and self.data["targetC"] != report["targetC"]
            ):
                self.schedule.note_manual()
            self.data = dict(report, observedAt=utc())
            self.last = now
        self.revision += 1
        self.changed.set()
        report = self.snapshot()
        # Health transitions are stored separately, not repeated at every sample.
        self.store.emit(
            self.id,
            "snapshot",
            {k: v for k, v in report.items() if k != "health"},
            live=report,
        )

    async def run(self):
        delay = 1
        while True:
            phase = "connect"
            try:
                await asyncio.wait_for(self.driver.connect(self.binding), 30)
                phase = "telemetry"
                stream = self.driver.observe()
                while True:
                    item = await asyncio.wait_for(anext(stream), 7)
                    self.publish(item)
                    delay = 1
            except Exception as exc:  # noqa: BLE001 - isolate each heater task
                from .health import DISCOVERY_FAILURES, reason

                code = reason(exc, phase)
                self.health.problem(code)
                self.link_issue = code
                self.link_failures += 1
                if code in DISCOVERY_FAILURES:
                    self.discovery_failures += 1
                else:
                    self.discovery_failures = 0
                logging.getLogger(__name__).warning(
                    "%s disconnected (%s, %s), failure %d, retry delay %ds",
                    self.id,
                    type(exc).__name__,
                    code,
                    self.link_failures,
                    delay,
                )
            finally:
                self.publish(None)
                try:
                    await asyncio.wait_for(self.driver.disconnect(), 5)
                except Exception:  # noqa: BLE001 - isolate transport failures
                    self.health.problem("disconnect_failed")
                    logging.getLogger(__name__).warning("%s disconnect failed", self.id)
            await asyncio.sleep(delay)
            delay = min(60, delay * 2)

    async def command(self, cmd, **options):
        async with self.lock:
            return await self._command_locked(cmd, **options)

    async def _command_locked(
        self, cmd, *, internal=False, profile_revision=None, maintenance=False
    ):
        if not isinstance(cmd, dict) or set(cmd) != {
            "requestId",
            "operation",
            "value",
            "expiresAt",
        }:
            raise ValueError("Malformed request")
        key, op, v = cmd["requestId"], cmd["operation"], cmd["value"]
        if (
            not isinstance(key, str)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", key)
            or (not internal and key.startswith("sched_"))
            or not isinstance(op, str)
            or not re.fullmatch(r"[A-Za-z]{1,40}", op)
            or type(v) not in (str, int, bool, float)
            or (isinstance(v, str) and len(v) > 32)
        ):
            raise ValueError("Invalid request")
        expiry = instant(cmd["expiresAt"])
        payload = encode([self.id, cmd])
        existing = self.store.lookup(key, payload)
        if existing:
            return existing
        result = dict(cmd, heaterId=self.id, status="pending", attemptedAt=utc())
        self.store.db.execute(
            "INSERT INTO commands VALUES (?,?,?)", (key, payload, encode(result))
        )
        self.store.emit(self.id, "command", result)

        def end(status, reason):
            return self.store.complete(result, status, reason)

        s = self.snapshot()
        if expiry <= time.time():
            return end("rejected", "expired")
        if internal and self.schedule.profile["revision"] != profile_revision:
            return end("rejected", "profile changed")
        why = validate(s, op, v)
        if why:
            return end("rejected", why)
        if (
            not internal
            and not maintenance
            and op in ("setTargetC", "start", "stop", "setMode")
        ):
            # An operator command after saving wins over a pending profile update.
            self.schedule.note_manual(op)
        if matches(s, op, v):
            return end("verified", "already set")
        epoch, rev = self.epoch, self.revision
        try:
            async with asyncio.timeout(9):
                await self.driver.apply(op, v)
                while True:
                    if epoch != self.epoch:
                        return end("unknown", "link lost")
                    if (
                        self.revision > rev
                        and self.snapshot()["connected"]
                        and matches(self.data, op, v)
                    ):
                        return end("verified", "device readback")
                    self.changed.clear()
                    await self.changed.wait()
        except Exception as exc:  # noqa: BLE001 - isolate transport failures
            from .health import reason

            self.health.problem(reason(exc, "command"))
            return end("unknown", "no confirmed readback")
