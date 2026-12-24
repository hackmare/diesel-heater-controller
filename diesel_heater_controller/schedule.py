"""Wall-clock scheduling. Deadlines are absolute. No catch-up outside the window."""

import asyncio
import json
import logging
import re
import time
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from .core import Conflict, encode, instant

# Build once when the scheduler loads, before accepting profile requests.
# Enumerating zone files during a save can delay it past the first change.
ZONE_NAMES = {key.lower(): key for key in available_timezones()}


def minute(text):
    if not isinstance(text, str) or not re.fullmatch(
        r"(?:[01]\d|2[0-3]):[0-5]\d", text
    ):
        raise ValueError("Expected HH:MM")
    return int(text[:2]) * 60 + int(text[3:])


def schedule_zone(value):
    if not isinstance(value, str):
        raise ValueError("Expected a time zone")
    name = value.strip()
    offset = re.fullmatch(r"UTC([+-])([0-9]{1,2})(?::00)?", name, re.IGNORECASE)
    if offset:
        # The IANA Etc/GMT names have the opposite sign from UTC offsets.
        sign = "+" if offset[1] == "-" else "-"
        hours = int(offset[2])
        name = f"Etc/GMT{sign}{hours}" if hours else "UTC"
    key = ZONE_NAMES.get(name.lower())
    if key is None:
        raise ValueError("Unknown zone")
    try:
        return ZoneInfo(key).key
    except ZoneInfoNotFoundError as e:
        raise ValueError("Unknown zone") from e


def check_profile(p):
    if not isinstance(p, dict) or set(p) != {
        "revision",
        "enabled",
        "zone",
        "entries",
        "windows",
        "overrideUntil",
    }:
        raise ValueError("Profile fields")
    if type(p["enabled"]) is not bool or type(p["revision"]) is not int:
        raise ValueError("Invalid profile")
    zone = schedule_zone(p["zone"])
    if p["overrideUntil"] is not None:
        instant(p["overrideUntil"])
    if not all(
        isinstance(p[k], list) and len(p[k]) <= 128 for k in ("entries", "windows")
    ):
        raise ValueError("Invalid list")
    used = set()
    periods = set()
    for item in p["entries"] + p["windows"]:
        if not isinstance(item, dict):
            raise TypeError("Invalid row")
        if "targetC" in item and (
            type(item["targetC"]) is not int or not 0 <= item["targetC"] <= 40
        ):
            raise ValueError("Invalid target")
        if set(item) == {"at", "targetC"}:
            key = instant(item["at"])
            if key in used:
                raise ValueError("Duplicate time")
            used.add(key)
            continue
        if "days" not in item or not isinstance(item["days"], list) or not item["days"]:
            raise ValueError("Missing days")
        for day in item["days"]:
            if type(day) is not int or not 0 <= day <= 6:
                raise ValueError("Weekday")
            if set(item) == {"days", "time", "targetC"}:
                key = (day, minute(item["time"]))
                if key in used:
                    raise ValueError("Duplicate time")
                used.add(key)
            elif set(item) == {"days", "start", "end"}:
                a, b = minute(item["start"]), minute(item["end"])
                if a == b:
                    raise ValueError("Empty window")
                for i in range(a, b if b > a else b + 1440):
                    m = (day * 1440 + i) % 10080
                    if m in periods:
                        raise ValueError("Overlapping windows")
                    periods.add(m)
            else:
                raise ValueError("Invalid row")
    if any("targetC" not in row for row in p["entries"]) or any(
        "start" not in row for row in p["windows"]
    ):
        raise ValueError("Wrong list")
    return zone


def inside(profile, dt):
    now = dt.weekday() * 1440 + dt.hour * 60 + dt.minute
    if not profile["windows"]:
        return True
    for w in profile["windows"]:
        a, b = minute(w["start"]), minute(w["end"])
        if any((now - 1440 * d - a) % 10080 < (b - a) % 1440 for d in w["days"]):
            return True
    return False


def due(p, now):
    dt = datetime.fromtimestamp(now, ZoneInfo(p["zone"]))
    if not p["enabled"]:
        return None
    if not inside(p, dt):
        return None
    if p["overrideUntil"] and instant(p["overrideUntil"]) > now:
        return None
    candidates = []
    for e in p["entries"]:
        if "at" in e:
            t = instant(e["at"])
            if t <= now < t + 60:
                candidates.append((t, e["targetC"]))
    if candidates:
        return max(candidates)
    if dt.fold:
        return None
    for e in p["entries"]:
        if (
            "days" in e
            and dt.weekday() in e["days"]
            and e["time"] == dt.strftime("%H:%M")
        ):
            t = dt.replace(second=0, microsecond=0).timestamp()
            return t, e["targetC"]
    return None


class Schedule:
    def __init__(self, h):
        self.h = h
        self.db = h.store.db
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS profiles(id TEXT PRIMARY KEY,body TEXT)"
        )
        row = self.db.execute(
            "SELECT body FROM profiles WHERE id=?", (h.id,)
        ).fetchone()
        self.profile = (
            json.loads(row[0])
            if row
            else {
                "revision": 0,
                "enabled": False,
                "zone": "UTC",
                "entries": [],
                "windows": [],
                "overrideUntil": None,
            }
        )
        self.saved_at = self.db.execute(
            "SELECT COALESCE(MAX(at),0) FROM events WHERE heater=? AND kind='profile'",
            (h.id,),
        ).fetchone()[0]

        self.checked = self.saved_at

    def audit_gap(self, now):
        # Reconstruct elapsed windows without ever calling a driver. The
        # command ledger distinguishes completed attempts from missed ones.
        start = max(self.checked, now - 7 * 86400)
        end = now - 60
        if end < start:
            return
        p, h = self.profile, self.h
        zone = ZoneInfo(p["zone"])
        times = set()
        for entry in p["entries"]:
            if "at" in entry:
                times.add(instant(entry["at"]))
                continue
            day = datetime.fromtimestamp(start, zone).date()
            last = datetime.fromtimestamp(end, zone).date()
            while day <= last:
                if day.weekday() in entry["days"]:
                    local = datetime.fromisoformat(f"{day}T{entry['time']}").replace(
                        tzinfo=zone
                    )
                    stamp = local.timestamp()
                    if datetime.fromtimestamp(stamp, zone) == local:
                        times.add(stamp)
                day += timedelta(days=1)
        for stamp in sorted(times):
            if not start <= stamp <= end:
                continue
            event = due(p, stamp)
            if not event or event[0] != stamp:
                continue
            key = f"sched_{h.id}_{int(stamp * 1000)}"
            if h.store.lookup(key):
                continue
            expiry = datetime.fromtimestamp(stamp + 60, UTC).isoformat()
            result = {
                "requestId": key,
                "heaterId": h.id,
                "operation": "setTargetC",
                "value": event[1],
                "attemptedAt": None,
                "expiresAt": expiry,
            }
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                self.db.execute(
                    "INSERT INTO commands VALUES (?,?,?)",
                    (key, encode(result), encode(result)),
                )
                h.store.complete(
                    result, "missed", "schedule elapsed without submission"
                )
        self.checked = end

    def save(self, p):
        zone = check_profile(p)
        if p["revision"] != self.profile["revision"]:
            raise Conflict("Stale revision")
        if (
            p["enabled"]
            and not self.h.driver.capabilities()["simulated"]
            and self.h.binding.get("allowSchedule") is not True
        ):
            raise ValueError("Hardware scheduling disabled")
        new = dict(p, zone=zone, revision=p["revision"] + 1)
        self.db.execute(
            "INSERT OR REPLACE INTO profiles VALUES (?,?)", (self.h.id, encode(new))
        )
        self.profile = new
        self.checked = self.saved_at = time.time()
        self.h.store.emit(self.h.id, "profile", new)
        return new

    async def tick(self, now):
        p = self.profile
        if not p["enabled"]:
            return
        h = self.h
        if (
            not h.driver.capabilities()["simulated"]
            and h.binding.get("allowSchedule") is not True
        ):
            return
        if now - self.checked >= 61:
            self.audit_gap(now)
        event = due(p, now)
        if not event:
            return
        t, value = event
        if t < self.saved_at:
            return
        key = f"sched_{h.id}_{int(t * 1000)}"
        if h.store.lookup(key):
            return
        if not h.snapshot()["connected"] and now < t + 50:
            return
        expiry = datetime.fromtimestamp(t, UTC) + timedelta(seconds=60)
        await h.command(
            {
                "requestId": key,
                "expiresAt": expiry.isoformat(),
                "operation": "setTargetC",
                "value": value,
            },
            internal=True,
            profile_revision=p["revision"],
        )

    async def run(self):
        while True:
            try:
                await self.tick(time.time())
            except Exception as exc:  # noqa: BLE001 - isolate each heater task
                logging.getLogger(__name__).error(
                    "Scheduler %s: %s", self.h.id, type(exc).__name__
                )
            await asyncio.sleep(0.5)
