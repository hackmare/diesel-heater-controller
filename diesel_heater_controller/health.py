"""Persistent per-heater health transitions. Never persist raw exceptions."""

import asyncio
import json
import time

from .core import encode, utc

CODES = {
    "discovery_start_timeout",
    "discovery_start_failed",
    "discovery_stop_timeout",
    "discovery_stop_failed",
    "device_not_seen",
    "authentication_failed",
    "link_lost",
    "write_capacity",
    "write_failed",
    "keepalive_failed",
    "stale_telemetry",
    "notification_overflow",
    "binding_mismatch",
    "service_mismatch",
}


# A scanner that cannot stop is just as unusable as one that cannot start.
# A successful scan with no heater present is not a service failure.
DISCOVERY_FAILURES = frozenset(
    {
        "discovery_start_timeout",
        "discovery_start_failed",
        "discovery_stop_timeout",
        "discovery_stop_failed",
    }
)


def reason(exc, phase):
    code = getattr(exc, "health_code", None)
    if isinstance(code, str) and code in CODES:
        return code
    return phase + ("_timeout" if isinstance(exc, TimeoutError) else "_failed")


class Health:
    def __init__(self, store, key):
        self.store = store
        self.key = key
        store.db.execute(
            "CREATE TABLE IF NOT EXISTS health_state(heater TEXT PRIMARY KEY,body TEXT,invocation TEXT)"
        )
        row = store.db.execute(
            "SELECT body,invocation FROM health_state WHERE heater=?", (key,)
        ).fetchone()
        self.invocation = row[1] if row else None
        self.data = (
            json.loads(row[0])
            if row
            else {
                "controllerRestarts": 0,
                "bluetoothRestarts": 0,
                "reconnections": 0,
                "bluetoothState": None,
                "lastIssue": None,
                "lastIssueAt": None,
                "bluetoothRestartAt": None,
                "reconnectedAt": None,
            }
        )

    def record(self, code, **changes):
        data = dict(self.data, event=code, at=utc(), **changes)
        with self.store.db:
            self.store.db.execute("BEGIN IMMEDIATE")
            self.store.db.execute(
                "INSERT OR REPLACE INTO health_state VALUES (?,?,?)",
                (self.key, encode(data), self.invocation),
            )
            self.store.emit(self.key, "health", data)
        self.data = data

    def startup(self):
        restart = "controllerStartedAt" in self.data
        self.record(
            "controller_restart" if restart else "controller_start",
            controllerStartedAt=utc(),
            controllerRestarts=self.data["controllerRestarts"] + int(restart),
        )

    def problem(self, code):
        self.record(code, lastIssue=code, lastIssueAt=utc())

    def recovered(self):
        self.record(
            "link_recovered",
            reconnections=self.data["reconnections"] + 1,
            reconnectedAt=utc(),
        )

    def service(self, state, invocation):
        old = self.data["bluetoothState"]
        if state == "active":
            restarted = self.invocation is not None and self.invocation != invocation
            self.invocation = invocation
            if restarted:
                self.record(
                    "bluetooth_restart",
                    bluetoothState=state,
                    bluetoothRestarts=self.data["bluetoothRestarts"] + 1,
                    bluetoothRestartAt=utc(),
                )
            elif old != state:
                self.record("bluetooth_active", bluetoothState=state)
        elif state != old:
            code = "bluetooth_" + state
            if state == "unsupported":
                self.record(code, bluetoothState=state)
            else:
                self.record(
                    code, bluetoothState=state, lastIssue=code, lastIssueAt=utc()
                )


async def recover_if_needed(targets, now):
    if not any(h.discovery_failures >= 3 for h in targets):
        return
    if any(h.snapshot()["connected"] for h in targets):
        return
    recover = getattr(targets[0].driver, "recover_service", None)
    if recover is None:
        return
    db = targets[0].store.db
    db.execute("CREATE TABLE IF NOT EXISTS bluetooth_recovery(at REAL NOT NULL)")
    attempts = [
        row[0]
        for row in db.execute(
            "SELECT at FROM bluetooth_recovery WHERE at > ?", (now - 3600,)
        )
    ]
    if len(attempts) >= 3 or any(now - at < 300 for at in attempts):
        return
    # Reserve the attempt before any external operation, including blocked attempts.
    db.execute("DELETE FROM bluetooth_recovery WHERE at <= ?", (now - 3600,))
    db.execute("INSERT INTO bluetooth_recovery VALUES (?)", (now,))
    for h in targets:
        h.health.record("bluetooth_recovery_attempt")
    try:
        result = await asyncio.wait_for(recover(), 30)
    except Exception:  # noqa: BLE001 - isolate recovery failures
        result = "restart_failed"
    if result not in {
        "unsupported",
        "inventory_unavailable",
        "devices_connected",
        "restart_requested",
        "restart_failed",
    }:
        result = "restart_failed"
    for h in targets:
        h.health.record("bluetooth_recovery_" + result)
        h.discovery_failures = 0


async def watch_service(probe, targets, *, recovery=False):
    while True:
        try:
            state, invocation = await asyncio.wait_for(probe(), 6)
        except Exception:  # noqa: BLE001 - monitoring must not disrupt control
            state, invocation = "unknown", None
        for h in targets:
            h.health.service(state, invocation)
        if state == "unsupported":
            return
        if recovery and state == "active":
            await recover_if_needed(targets, time.time())
        await asyncio.sleep(15)
