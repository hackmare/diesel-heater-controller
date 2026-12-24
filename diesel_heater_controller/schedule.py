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


def latest_weekly(p, now):
    """Find the last applicable weekly change in local calendar order."""
    if not p["enabled"] or (p["overrideUntil"] and now < instant(p["overrideUntil"])):
        return None
    zone = ZoneInfo(p["zone"])
    local = datetime.fromtimestamp(now, zone)
    if not inside(p, local):
        return None
    # Include last week's same weekday when today's first entry is still ahead.
    for offset in range(8):
        day = local.date() - timedelta(days=offset)
        latest = None
        for entry in p["entries"]:
            if day.weekday() not in entry.get("days", ()):
                continue
            wall = datetime.fromisoformat(f"{day}T{entry['time']}").replace(tzinfo=zone)
            stamp = wall.timestamp()
            # The first fold is the scheduled occurrence. Skip a nonexistent minute.
            if stamp > now or datetime.fromtimestamp(stamp, zone) != wall:
                continue
            if inside(p, wall) and (latest is None or stamp > latest[0]):
                latest = (stamp, entry["targetC"])
        if latest:
            return latest
    return None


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
    latest = max(candidates, default=None)
    if dt.fold:
        return latest
    for e in p["entries"]:
        if (
            "days" in e
            and dt.weekday() in e["days"]
            and e["time"] == dt.strftime("%H:%M")
        ):
            t = dt.replace(second=0, microsecond=0).timestamp()
            if latest is None or t > latest[0]:
                return t, e["targetC"]
    return latest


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
        self._weekly_key = None
        self.pending_save = None

        self.db.execute(
            "CREATE TABLE IF NOT EXISTS manual_settings("
            "heater TEXT PRIMARY KEY, revision INTEGER, at REAL)"
        )
        row = self.db.execute(
            "SELECT at FROM manual_settings WHERE heater=? AND revision=?",
            (h.id, self.profile["revision"]),
        ).fetchone()
        self.manual_at = row[0] if row else None

    def note_manual(self):
        if not self.profile["enabled"]:
            return
        self.pending_save = None
        self.manual_at = time.time()
        self.db.execute(
            "INSERT OR REPLACE INTO manual_settings VALUES (?,?,?)",
            (self.h.id, self.profile["revision"], self.manual_at),
        )

    def current_weekly(self, now):
        p = self.profile
        if not p["enabled"] or (
            p["overrideUntil"] and now < instant(p["overrideUntil"])
        ):
            return None
        # Weekly times and window boundaries have minute precision. A pause
        # can expire mid-minute, so evaluate it before using the cached result.
        key = (p["revision"], int(now // 60))
        if self._weekly_key != key:
            self._weekly = latest_weekly(p, now)
            self._weekly_key = key
        return self._weekly

    def weekly_snapshot(self):
        entry = self.current_weekly(time.time())
        if entry is None:
            return None
        stamp, target = entry
        return {
            "effectiveAt": datetime.fromtimestamp(stamp, UTC).isoformat(),
            "targetC": target,
            "revision": self.profile["revision"],
        }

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
                    result,
                    "missed",
                    "superseded by manual setting"
                    if self.manual_at is not None
                    and stamp <= self.manual_at < stamp + 60
                    else "schedule elapsed without submission",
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
        self.manual_at = None
        self.checked = self.saved_at = time.time()
        # A new profile is an explicit edit, not a replay of past commands.
        # Only consider a live running thermostat at the time of the save.
        self.pending_save = None
        entry = self.current_weekly(self.saved_at)
        if entry and entry[0] < self.saved_at and self.ready_to_apply():
            self.pending_save = (entry, self.h.epoch)
        self.h.store.emit(self.h.id, "profile", new)
        return new

    def ready_to_apply(self):
        s = self.h.snapshot()
        return (
            s["connected"]
            and s["state"] == "running"
            and s.get("mode") == "thermostat"
            and s.get("fault") is None
            and s.get("targetC") is not None
            and "setTargetC" in s["capabilities"]["operations"]
        )

    async def tick(self, now):
        # Decide precedence under the same lock used by commands and profile edits.
        if self.h.lock.locked():
            return
        async with self.h.lock:
            await self._tick_locked(now)

    async def _tick_locked(self, now):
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
        pending, self.pending_save = self.pending_save, None
        if event and event[0] >= self.saved_at:
            t, value = event
            if self.manual_at is not None and self.manual_at >= t:
                return
            key = f"sched_{h.id}_{int(t * 1000)}"
        elif pending:
            entry, epoch = pending
            if (
                not self.saved_at <= now < self.saved_at + 60
                or epoch != h.epoch
                or not self.ready_to_apply()
                or self.current_weekly(now) != entry
            ):
                return
            t, value = self.saved_at, entry[1]
            key = f"sched_{h.id}_save_{p['revision']}_{int(t * 1000)}"
        else:
            return
        if h.store.lookup(key):
            return
        if not h.snapshot()["connected"] and now < t + 50:
            return
        expiry = datetime.fromtimestamp(t, UTC) + timedelta(seconds=60)
        await h._command_locked(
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
