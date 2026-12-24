# diesel-heater-controller
Standalone diesel heater service for temperature profiles, schedules, telemetry and pluggable device connectors.

## Project status

The development build includes a simulator, authenticated local API, SQLite command history and per-heater scheduling. Start with the [simulator and service guide](docs/operations.md). A scheduled setpoint may trigger factory Auto Start/Stop. Windows restrict scheduled changes only. Explicit [scheduled starts and stops](docs/interface.md#timed-settings-and-scheduled-power) require a working controller and connection. A missed stop can leave the heater running.

Each heater has its own [named profiles and activation calendars](docs/interface.md#named-profiles).

**Saving an enabled weekly profile may immediately adjust a running thermostat.** See [current weekly target](docs/interface.md#current-weekly-target) for manual changes and safety checks.

The controller runs independently of Signal K. Each connector has a separate session and command lock. A stale connection blocks commands. Review the [API and profile example](docs/interface.md).

[Interface notes](docs/interface.md) · [Synthetic snapshot](docs/example.json)

## Related projects

- [diesel-heater-hcalory-ble](https://github.com/hackmare/diesel-heater-hcalory-ble)
- [signalk-diesel-heater](https://github.com/hackmare/signalk-diesel-heater)

## Development

Run the tests from the repository root.

```sh
python3 -m unittest discover -s tests
```

The draft targets API v1. Packages will use independent semantic versions. No release has been published.

## License

[MIT](LICENSE)

## Multiple heaters

Repeat `--heater ID` on `heaterctl init` to create any number of independent simulators.
For real devices, add one binding per ID in the private controller configuration.
See [multiple heater setup](docs/operations.md#configure-multiple-heaters) for examples,
restart behaviour and the practical limits of simultaneous radio connections.

### Manual HH10 and maintenance tracking

**Do not run remotely.** Supervise at the physical controller. The Pi can
lose its ability to restore the original gear. See [maintenance behavior and
permissions](docs/interface.md#attended-hh10-run) before use. Runtime tracking
starts with this controller version and excludes telemetry gaps.
