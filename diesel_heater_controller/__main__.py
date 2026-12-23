import argparse
import fcntl
import json
import os
import secrets
import stat
from importlib.metadata import entry_points
from pathlib import Path

from aiohttp import web

from .api import application
from .connector import Simulator
from .core import Heater, Store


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
    return application(heaters, store, config["token"])


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["init", "serve"])
    parser.add_argument("config", type=Path)
    args = parser.parse_args()
    path = args.config.resolve()
    if args.action == "init":
        with path.open("x") as f:
            json.dump(
                {
                    "token": secrets.token_urlsafe(32),
                    "database": str(path.with_suffix(".sqlite")),
                    "port": 8765,
                    "heaters": {"demo": {"connector": "simulator"}},
                },
                f,
                indent=2,
            )
        return
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        parser.error("Config must be private (chmod 600)")
    config = json.loads(path.read_text())
    with open(config["database"] + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        web.run_app(
            build(config), host="127.0.0.1", port=config["port"], access_log=None
        )


if __name__ == "__main__":
    main()
