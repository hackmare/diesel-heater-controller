"""Per-heater profile selection. Only the selected schedule reaches the driver."""

import json
import time

from .core import Conflict, encode, instant
from .recurrence import SECONDS
from .schedule import check_profile, occurrences


def validate_name(name):
    if (
        not isinstance(name, str)
        or not name.isprintable()
        or not name.strip()
        or name != name.strip()
        or len(name) > 80
    ):
        raise ValueError("Invalid profile name")


def validate_calendar(profile, calendar):
    if not isinstance(calendar, list) or len(calendar) > 128:
        raise ValueError("Invalid activation calendar")
    # Calendar rows share the existing weekly, dated and recurrence validators.
    for row in calendar:
        if not isinstance(row, dict) or "action" in row:
            raise ValueError("Expected activation time")
    check_profile(
        dict(profile, entries=[dict(row, action="start") for row in calendar])
    )


class Profiles:
    def __init__(self, schedule):
        self.s = schedule
        self.db = schedule.db
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS profile_books(heater TEXT PRIMARY KEY, body TEXT)"
        )
        row = self.db.execute(
            "SELECT body FROM profile_books WHERE heater=?", (schedule.h.id,)
        ).fetchone()
        self.book = (
            json.loads(row[0])
            if row
            else {
                "active": "Default",
                "generation": 0,
                "cursor": 0,
                "items": [
                    {
                        "name": "Default",
                        "calendar": [],
                        "ages": [],
                        "profile": schedule.profile,
                    }
                ],
            }
        )
        self.checked = self.book["cursor"]

    @property
    def active(self):
        return self.book["active"]

    @property
    def revision(self):
        return self.book["generation"] + self.s.profile["revision"]

    def read(self):
        return {
            "revision": self.revision,
            "active": self.active,
            "items": [
                {
                    "name": i["name"],
                    "calendar": i["calendar"],
                    "profile": self.s.profile
                    if i["name"] == self.active
                    else i["profile"],
                }
                for i in self.book["items"]
            ],
        }

    def update(self, cmd):
        if not isinstance(cmd, dict) or type(cmd.get("revision")) is not int:
            raise ValueError("Missing revision")
        if cmd["revision"] != self.revision:
            raise Conflict("Profiles changed")
        name = cmd.get("name")
        validate_name(name)
        action = cmd.get("action")
        fields = {"action", "revision", "name"}
        if action in ("create", "save"):
            fields.update(("profile", "calendar"))
        if set(cmd) != fields or action not in ("create", "save", "activate", "delete"):
            raise ValueError("Invalid profile request")
        book = self.copy()
        items = book["items"]
        item = next((i for i in items if i["name"] == name), None)
        if action == "create":
            if any(i["name"].casefold() == name.casefold() for i in items):
                raise Conflict("Name already in use")
            item = {"name": name, "calendar": [], "ages": []}
            items.append(item)
        elif not item:
            raise ValueError("Unknown profile")
        now = time.time()
        if action == "delete":
            if name == self.active:
                raise Conflict("Cannot delete active profile")
            items.remove(item)
        elif action == "activate":
            book["cursor"] = now
            book["active"] = name
        else:
            p, cal = cmd["profile"], cmd["calendar"]
            zone = check_profile(p)
            validate_calendar(p, cal)
            prior = item.get("profile", {})
            old = prior.get("entries", [])
            ordered = [e for e in old if e in p["entries"]] + [
                e for e in p["entries"] if e not in old
            ]
            ages = []
            for row in cal:
                if row in item["calendar"] and prior.get("zone") == zone:
                    ages.append(item["ages"][item["calendar"].index(row)])
                else:
                    ages.append([now, self.revision + 1])
            item.update(
                profile=dict(p, zone=zone, entries=ordered), calendar=cal, ages=ages
            )
        self.commit(book, name == book["active"])
        return self.read()

    def copy(self):
        book = json.loads(encode(self.book))
        for i in book["items"]:
            if i["name"] == self.active:
                i["profile"] = self.s.profile
        return book

    def commit(self, book, apply, scheduled=None):
        if not apply and scheduled is None:
            book["generation"] += 1
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if apply:
                dest = next(i for i in book["items"] if i["name"] == book["active"])
                dest["profile"] = self.s.save(
                    dict(dest["profile"], revision=self.s.profile["revision"]),
                    switch=book["active"] != self.active,
                    activation=scheduled,
                )
            self.db.execute(
                "INSERT OR REPLACE INTO profile_books VALUES (?,?)",
                (self.s.h.id, encode(book)),
            )
        self.book = book
        self.checked = max(self.checked, book["cursor"])

    def tick(self, now):
        if now <= self.checked:
            return
        latest = None
        for i in self.book["items"]:
            for row, (added, rank) in zip(i["calendar"], i["ages"], strict=True):
                start = max(added, self.checked)
                if start >= now:
                    continue
                # Bound startup recovery even for minute recurrences created years ago.
                if row.get("unit") in SECONDS:
                    end = min(now, instant(row["through"])) if "through" in row else now
                    start = max(start, end - row["every"] * SECONDS[row["unit"]])
                elif "days" in row:
                    start = max(start, now - 15 * 86400)
                profile = self.s.profile if i["name"] == self.active else i["profile"]
                p = {"zone": profile["zone"], "entries": [row]}
                for t, _, _, _ in occurrences(p, start, now):
                    if t > start and (latest is None or (t, rank) > latest[:2]):
                        latest = (t, rank, i["name"])
        if latest:
            stamp, _, name = latest
            book = self.copy()
            book.update(active=name, cursor=stamp)
            # Reconstruct the selection after downtime without replaying old actions.
            self.commit(book, name != self.active, scheduled=max(stamp, self.s.started))
        self.checked = now
