# diesel-heater-controller
Standalone diesel heater service for temperature profiles, schedules, telemetry and pluggable device connectors.

## Project status

Interface design. No operational heater control is included in this draft.

Define the shared API and keep scheduling independent of Signal K and device protocols.

[Interface notes](docs/interface.md) · [Synthetic snapshot](docs/example.json)

## Related projects

- [diesel-heater-hcalory-ble](https://github.com/hackmare/diesel-heater-hcalory-ble)
- [signalk-diesel-heater](https://github.com/hackmare/signalk-diesel-heater)

## Roadmap

- [ ] Build the simulator and command history
- [ ] Test unattended scheduling, rest windows and recovery on macOS
- [ ] Validate service operation on OpenPlotter Linux

## Development

Run the example check from the repository root.

```sh
python3 -m unittest discover -s tests
```

The draft targets API v1. Packages will use independent semantic versions. No release has been published.

## License

[MIT](LICENSE)
