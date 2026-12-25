import argparse
import fcntl
import json
import logging
import os
import secrets
import stat
from importlib.metadata import entry_points
from pathlib import Path

from aiohttp import web

from .api import application
from .connector import Simulator
from .core import Heater, Store, validate_heater_id


def unique_object(pairs):
    # Ordinary JSON parsing silently keeps the last identically named heater.
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(
                "Duplicate configuration key. Use unique heater IDs and fields."
            )
        result[key] = value
    return result


def build(config):
    plugs = {p.name: p for p in entry_points(group="diesel_heater.connectors")}
    store = Store(config["database"])
    heaters = {}
    used = set()
    for name, item in config["heaters"].items():
        kind = item["connector"]
        binding = item.get("binding", {})
        if kind == "simulator":
            driver = Simulator()
        else:
            key = binding["address"].upper()
            if key in used:
                raise ValueError("Duplicate device binding")
            used.add(key)
            driver = plugs[kind].load()()
        heaters[name] = Heater(name, driver, binding, store)
    if not heaters:
        raise ValueError("No heaters configured")
    recovery = config.get("bluetoothRecovery", False)
    if type(recovery) is not bool:
        raise ValueError("bluetoothRecovery must be boolean")
    return application(heaters, store, config["token"], bluetooth_recovery=recovery)


def main():
    logging.basicConfig()
    logging.getLogger("diesel_heater_controller.core").setLevel(logging.INFO)
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["init", "serve"])
    parser.add_argument("config", type=Path)
    parser.add_argument(
        "--heater",
        action="append",
        type=validate_heater_id,
        metavar="ID",
        help="Create a simulator with this ID during init. Repeat per heater.",
    )
    args = parser.parse_args()
    if args.heater and args.action != "init":
        parser.error("--heater applies only to init")
    names = args.heater or ["demo"]
    if len(set(names)) != len(names):
        parser.error("Duplicate heater ID")
    path = args.config.resolve()
    if args.action == "init":
        with path.open("x") as f:
            json.dump(
                {
                    "token": secrets.token_urlsafe(32),
                    "database": str(path.with_suffix(".sqlite")),
                    "port": 8765,
                    "heaters": {name: {"connector": "simulator"} for name in names},
                },
                f,
                indent=2,
            )
        return
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        parser.error("Config must be private (chmod 600)")
    try:
        config = json.loads(path.read_text(), object_pairs_hook=unique_object)
    except ValueError as exc:
        parser.error(str(exc))
    with open(config["database"] + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        web.run_app(
            build(config), host="127.0.0.1", port=config["port"], access_log=None
        )


if __name__ == "__main__":
    main()
