"""Wall-clock scheduling with bounded command deadlines and target-only link recovery."""

import asyncio
import json
import logging
import re
import time
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from .core import Conflict, encode, instant
from .recurrence import repeat_times, validate_repeat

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
    for item in p["entries"]:
        if not isinstance(item, dict):
            raise TypeError("Invalid row")
        power = "action" in item
        if power:
            if item["action"] not in ("start", "stop"):
                raise ValueError("Invalid power action")
        elif type(item.get("targetC")) is not int or not 0 <= item["targetC"] <= 40:
            raise ValueError("Invalid target")
        keys = set(item) - ({"action"} if power else {"targetC"})
        if power and keys in (
            {"at", "every", "unit"},
            {"at", "every", "unit", "through"},
        ):
            validate_repeat(item)
            slots = [(instant(item["at"]), None)]
        elif keys == {"at"} or (not power and keys == {"at", "until"}):
            t = instant(item["at"])
            if "until" in item and instant(item["until"]) <= t:
                raise ValueError("Invalid end")
            slots = [(t, item.get("until"))]
        elif keys == {"days", "time"} or (
            not power and keys == {"days", "time", "end"}
        ):
            if "end" in item and minute(item["end"]) == minute(item["time"]):
                raise ValueError("Empty interval")
            slots = [(d, minute(item["time"]), item.get("end")) for d in weekdays(item)]
        else:
            raise ValueError("Invalid entry")
        for slot in slots:
            key = (power, slot)
            if key in used:
                raise ValueError("Duplicate time")
            used.add(key)
    for item in p["windows"]:
        if not isinstance(item, dict) or set(item) != {"days", "start", "end"}:
            raise ValueError("Invalid window")
        a, b = minute(item["start"]), minute(item["end"])
        if a == b:
            raise ValueError("Empty window")
        for day in weekdays(item):
            for i in range(a, b if b > a else b + 1440):
                m = (day * 1440 + i) % 10080
                if m in periods:
                    raise ValueError("Overlapping windows")
                periods.add(m)
    return zone


def weekdays(item):
    days = item["days"]
    if (
        not isinstance(days, list)
        or not days
        or any(type(d) is not int or not 0 <= d <= 6 for d in days)
    ):
        raise ValueError("Invalid days")
    return days


def inside(profile, dt):
    now = dt.weekday() * 1440 + dt.hour * 60 + dt.minute
    if not profile["windows"]:
        return True
    for w in profile["windows"]:
        a, b = minute(w["start"]), minute(w["end"])
        if any((now - 1440 * d - a) % 10080 < (b - a) % 1440 for d in w["days"]):
            return True
    return False


def permitted(p, stamp):
    return (
        p["enabled"]
        and (not p["overrideUntil"] or stamp >= instant(p["overrideUntil"]))
        and inside(p, datetime.fromtimestamp(stamp, ZoneInfo(p["zone"])))
    )


def wall(day, clock, zone):
    local = datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=zone)
    stamp = local.timestamp()
    return stamp if datetime.fromtimestamp(stamp, zone) == local else None


def occurrences(p, start, end, temperatures_only=False):
    """Yield (start, exclusive end, creation order, row) in the requested range."""
    zone = ZoneInfo(p["zone"])
    first = datetime.fromtimestamp(start, zone).date() - timedelta(days=1)
    last = datetime.fromtimestamp(end, zone).date()
    for rank, e in enumerate(p["entries"]):
        if temperatures_only and "action" in e:
            continue
        if "every" in e:
            for t in repeat_times(e, start, end, zone):
                yield t, None, rank, e
            continue
        if "at" in e:
            t = instant(e["at"])
            until = instant(e["until"]) if "until" in e else None
            if t <= end and (until is None or until >= start):
                yield t, until, rank, e
            continue
        day = first
        while day <= last:
            if day.weekday() in e["days"]:
                t = wall(day, e["time"], zone)
                if t is not None and t <= end:
                    until = None
                    if "end" in e:
                        finish = day + timedelta(days=int(e["end"] < e["time"]))
                        until = wall(finish, e["end"], zone)
                        if until is None or until <= t:
                            day += timedelta(days=1)
                            continue
                    yield t, until, rank, e
            day += timedelta(days=1)


def winner(p, now, weekly=False):
    """Point changes last to the next point. Active periods compete by edit order."""
    base = None
    active = []
    for t, until, rank, e in occurrences(
        p, now - 8 * 86400, now, temperatures_only=True
    ):
        if "action" in e or (weekly and "at" in e):
            continue
        if not inside(p, datetime.fromtimestamp(t, ZoneInfo(p["zone"]))):
            continue
        if until is None:
            if base is None or (t, rank) > base[:2]:
                base = (t, rank, e)
        elif now < until:
            active.append((t, rank, e))
    if base:
        active.append(base)
    return max(active, key=lambda x: x[1], default=None)


def latest_weekly(p, now):
    if not permitted(p, now):
        return None
    w = winner(p, now, weekly=True)
    return (w[0], w[2]["targetC"]) if w else None


def changes(p, start, end):
    """Return only effective changes. Hidden boundaries do not end manual holds."""
    bounds = set()
    power = {}
    for t, until, _, e in occurrences(p, start, end):
        if start <= t <= end:
            if "action" in e:
                if power.get(t) != "stop":
                    power[t] = e["action"]
            else:
                bounds.add(t)
        if until is not None and start <= until <= end:
            bounds.add(until)
    for t in sorted(bounds | power.keys()):
        if not permitted(p, t):
            continue
        if t in power:
            yield t, power[t], True
        if t in bounds:
            before, after = winner(p, t - 0.000001), winner(p, t)
            if before != after and power.get(t) != "stop":
                yield t, "setTargetC", after[2]["targetC"] if after else None


def due(p, now):
    if not permitted(p, now):
        return None
    return max(
        (
            (t, v)
            for t, op, v in changes(p, now - 60, now)
            if op == "setTargetC" and now < t + 60
        ),
        default=None,
    )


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
        self.started = time.time()
        self._weekly_key = None
        self.pending_save = None
        self.recovery_pending = None

        self.db.execute(
            "CREATE TABLE IF NOT EXISTS manual_settings("
            "heater TEXT PRIMARY KEY, revision INTEGER, at REAL)"
        )
        row = self.db.execute(
            "SELECT at FROM manual_settings WHERE heater=? AND revision=?",
            (h.id, self.profile["revision"]),
        ).fetchone()
        self.manual_at = row[0] if row else None

        self.db.execute(
            "CREATE TABLE IF NOT EXISTS period_restore(heater TEXT PRIMARY KEY, target INTEGER, until REAL)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS power_manual(heater TEXT PRIMARY KEY, at REAL)"
        )
        row = self.db.execute(
            "SELECT at FROM power_manual WHERE heater=?", (h.id,)
        ).fetchone()
        self.power_manual = row[0] if row else None

        from .profiles import Profiles

        self.profiles = Profiles(self)

    def note_manual(self, operation="setTargetC"):
        if not self.profile["enabled"]:
            return
        self.pending_save = None
        self.recovery_pending = None
        self.manual_at = time.time()
        if operation in ("start", "stop"):
            self.power_manual = self.manual_at
            self.db.execute(
                "INSERT OR REPLACE INTO power_manual VALUES (?,?)",
                (self.h.id, self.manual_at),
            )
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
        for stamp, op, value in changes(p, start, end):
            key = self.event_key(stamp, op)
            if h.store.lookup(key):
                continue
            expiry = datetime.fromtimestamp(stamp + 60, UTC).isoformat()
            result = {
                "requestId": key,
                "heaterId": h.id,
                "operation": op,
                "value": value,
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

    def save(self, p, *, switch=False, activation=None):
        zone = check_profile(p)
        if p["revision"] != self.profile["revision"]:
            raise Conflict("Stale revision")
        if (
            p["enabled"]
            and not self.h.driver.capabilities()["simulated"]
            and self.h.binding.get("allowSchedule") is not True
        ):
            raise ValueError("Hardware scheduling disabled")
        old = self.profile
        # Keep creation order durable without relying on the editor's display order.
        # Editing a row replaces it. A resubmitted unchanged row retains its age.
        entries = [e for e in old["entries"] if e in p["entries"]]
        entries.extend(e for e in p["entries"] if e not in old["entries"])
        new = dict(
            p,
            entries=p["entries"] if switch else entries,
            zone=zone,
            revision=p["revision"] + 1,
        )
        now = time.time()
        before = winner(old, now) if permitted(old, now) else None
        current = winner(new, now) if permitted(new, now) else None
        self.db.execute(
            "INSERT OR REPLACE INTO profiles VALUES (?,?)", (self.h.id, encode(new))
        )
        if switch or not current or not any(k in current[2] for k in ("end", "until")):
            self.clear_restore()
        self.profile = json.loads(encode(new))
        self.manual_at = None
        self.checked = self.saved_at = activation if activation is not None else now
        self.pending_save = None
        if (
            current
            and current[0] < self.saved_at
            and self.ready_to_apply()
            and (switch or not before or before[2] != current[2])
            and ("days" in current[2] or "until" in current[2])
        ):
            self.pending_save = (current, self.h.epoch)
        self.h.store.emit(self.h.id, "profile", new)
        return new

    def cleaning_context(self, now):
        p = self.profile
        current = winner(p, now) if permitted(p, now) else None
        return {
            "previousScheduleEnabled": p["enabled"],
            "previousProfile": self.profiles.active,
            "previousScheduleEntry": current[2] if current else None,
        }

    def target_after_cleaning(self, cycle, now):
        """Resume the live schedule while retaining a manual hold until a change."""
        p = self.profile
        previous = cycle["previousTargetC"]
        if not permitted(p, now) or (
            not self.h.driver.capabilities()["simulated"]
            and self.h.binding.get("allowSchedule") is not True
        ):
            return previous
        started = instant(cycle["startedAt"])
        latest = max(
            (
                (t, value)
                for t, op, value in changes(p, max(started, self.saved_at), now)
                if op == "setTargetC"
            ),
            default=None,
        )
        current = winner(p, now)
        if latest is None:
            # A newly selected or edited active profile can take effect during
            # cleaning even without another time boundary.
            if (
                self.saved_at < started
                or not current
                or (
                    self.profiles.active == cycle.get("previousProfile")
                    and current[2] == cycle.get("previousScheduleEntry")
                )
                or not ("days" in current[2] or "until" in current[2])
            ):
                return previous
            latest = (self.saved_at, current[2]["targetC"])
        stamp, target = latest
        if self.manual_at is not None and self.manual_at >= stamp:
            return previous
        if target is None:
            restore = self.db.execute(
                "SELECT target,until FROM period_restore WHERE heater=?", (self.h.id,)
            ).fetchone()
            target = restore[0] if restore and restore[1] == stamp else previous
        if current and ("end" in current[2] or "until" in current[2]):
            self.remember_target(stamp, now, previous_target=previous)
        else:
            self.clear_restore()
        return target

    def note_recovery(self):
        # Only the first fresh observation following an outage arms recovery.
        self.recovery_pending = (self.h.epoch, self.profile["revision"])

    async def reconcile_missed_target(self, now):
        pending, self.recovery_pending = self.recovery_pending, None
        h, p = self.h, self.profile
        if pending != (h.epoch, p["revision"]) or not self.ready_to_apply():
            return
        if not permitted(p, now):
            return
        # Take only the most recent effective target boundary. Do not replay
        # stale power commands or expired scoped overrides.
        latest = None
        for t, op, value in changes(p, max(self.saved_at, now - 7 * 86400), now):
            if op == "setTargetC":
                latest = (t, value)
            elif op == "stop":
                latest = None
        if latest is None:
            return
        t, value = latest
        if value is None or (self.manual_at is not None and self.manual_at >= t):
            return
        original = h.store.lookup(self.event_key(t, "setTargetC"))
        if not original or not (
            original["status"] == "missed"
            and original["reason"] == "schedule elapsed without submission"
            or original["status"] == "rejected"
            and original["reason"] == "no fresh connection"
        ):
            return
        # Current target can be applied safely only to an already-running
        # thermostat. A new id and deadline preserve the original missed event.
        current = winner(p, now)
        if not current or current[2]["targetC"] != value:
            return
        if "end" in current[2] or "until" in current[2]:
            self.remember_target(t, now)
        else:
            self.clear_restore()
        key = f"sched_{h.id}_recovery_{p['revision']}_{int(t * 1000)}"
        await self.submit(now, "setTargetC", value, key, now)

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
            self.profiles.tick(now)
            await self._tick_locked(now)

    async def _tick_locked(self, now):
        p = self.profile
        if not p["enabled"]:
            self.recovery_pending = None
            return
        h = self.h
        if (
            not h.driver.capabilities()["simulated"]
            and h.binding.get("allowSchedule") is not True
        ):
            return
        if now - self.checked >= 61:
            # Limit recovery work so long outages cannot delay current commands.
            self.checked = max(self.checked, now - 7 * 86400)
            self.audit_gap(min(now, self.checked + 3660))
        pending, self.pending_save = self.pending_save, None
        if not permitted(p, now):
            self.recovery_pending = None
            return
        events = {}
        for t, op, v in changes(p, max(self.saved_at, now - 60), now):
            manual = self.manual_at if op == "setTargetC" else self.power_manual
            if now < t + 60 and (manual is None or manual < t):
                events["target" if op == "setTargetC" else "power"] = (t, op, v)
        if "power" in events:
            stamp, action, _ = events["power"]
            key = self.event_key(stamp, action)
            result = h.store.lookup(key)
            if not result:
                # Never recover a start from before process startup or link recovery.
                if action == "start" and stamp < max(self.started, h.link_since or 0):
                    return
                await self.submit(stamp, action, True, key, now)
                return
            if result["status"] != "verified":
                return
            if action == "stop" and events.get("target", (0,))[0] <= stamp:
                return
        cycle = h.maintenance.cycle
        if (
            cycle.get("previousMode") == "thermostat" or cycle.get("returnOff")
        ) and cycle["phase"] in (
            "starting",
            "warming",
            "running",
            "restoring",
            "cooling",
        ):
            return
        if "target" in events:
            t, op, value = events["target"]
            key = self.event_key(t, op)
        elif pending:
            entry, epoch = pending
            if (
                not self.saved_at <= now < self.saved_at + 60
                or epoch != h.epoch
                or not self.ready_to_apply()
                or winner(p, now) != entry
            ):
                return
            t, value = self.saved_at, entry[2]["targetC"]
            key = f"sched_{h.id}_save_{p['revision']}_{int(t * 1000)}"
        else:
            if self.recovery_pending is not None:
                await self.reconcile_missed_target(now)
            return
        if h.store.lookup(key):
            if self.recovery_pending is not None:
                await self.reconcile_missed_target(now)
            return
        current = winner(p, now)
        if value is None:
            restore = self.db.execute(
                "SELECT target,until FROM period_restore WHERE heater=?", (h.id,)
            ).fetchone()
            if not restore or restore[1] != t or not self.ready_to_apply():
                return
            value = restore[0]
        elif current and ("end" in current[2] or "until" in current[2]):
            if not self.ready_to_apply():
                return
            self.remember_target(t, now)
        else:
            self.clear_restore()
        await self.submit(t, "setTargetC", value, key, now)

    def clear_restore(self):
        self.db.execute("DELETE FROM period_restore WHERE heater=?", (self.h.id,))

    def remember_target(self, stamp, now, *, previous_target=None):
        # Nested overrides share the target observed before the first period.
        active = [
            end
            for start, end, _, _ in occurrences(
                self.profile, now, now, temperatures_only=True
            )
            if end is not None and start <= now < end
        ]
        until = max(active)
        self.db.execute(
            """INSERT INTO period_restore VALUES (?,?,?)
            ON CONFLICT(heater) DO UPDATE SET
            target=CASE WHEN period_restore.until>=? THEN period_restore.target ELSE excluded.target END,
            until=excluded.until""",
            (
                self.h.id,
                self.h.data["targetC"] if previous_target is None else previous_target,
                until,
                stamp,
            ),
        )

    def event_key(self, t, op):
        suffix = "" if op == "setTargetC" else "_" + op
        return f"sched_{self.h.id}_{int(t * 1000)}{suffix}"

    async def submit(self, t, op, value, key, now):
        h = self.h
        if h.store.lookup(key):
            return
        if op != "start" and not h.snapshot()["connected"] and now < t + 50:
            return
        expiry = datetime.fromtimestamp(t, UTC) + timedelta(seconds=60)
        await h._command_locked(
            {
                "requestId": key,
                "expiresAt": expiry.isoformat(),
                "operation": op,
                "value": value,
            },
            internal=True,
            profile_revision=self.profile["revision"],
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
