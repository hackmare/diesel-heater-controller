# diesel-heater-controller
Standalone diesel heater service for temperature profiles, schedules, telemetry and pluggable device connectors.

## Project status

The development build includes a simulator, authenticated local API, SQLite command history and per-heater scheduling. Start with the [simulator and service guide](docs/operations.md). A scheduled setpoint may trigger factory Auto Start/Stop. Windows restrict scheduled changes only. Physical rest periods remain under factory control.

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
